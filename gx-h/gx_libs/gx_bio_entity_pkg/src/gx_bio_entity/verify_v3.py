"""Option 2B unified all-modality structural-biology verifier (`org.gx.bio.structure_verifier/3`).

Clean two-stage pipeline with strict architectural boundaries:
  - Stage A (Dual Input Adapters -> `list[ObservationGroup]`):
      * Adapter A (`candidate_cohort`): parses `gx.candidate_cohort/4` validated against host-supplied
        frozen `contracts/science_io.schema.json` (full root + `$defs`), grouping representations
        strictly by producer-declared `evaluation_id` (NEVER `comp_id`, NEVER file bytes).
      * Adapter B (`structure_inference`): parses native `.cif`/`.mmcif`/`.pdb` outputs + optional
        `inference.json` index + optional frozen admission `request` JSON (read via read-only
        `MethodContext(writable=False)`), grouping strictly by producer-declared `(entry, seed, sample)`
        or flagging `independence_unproven=True` when no shared provenance links staged files.
  - Stage B (Single Unified `EntityBundle` Core — ZERO tool/modality/document-type branching):
      * Parses every staged structure via Gemmi `gx_bio_entity.parse_structure`.
      * Role-agnostic all-atom geometry (`compute_all_atom_geometry`) runs unconditionally on every
        structure (monomers, apo polymers, homomultimers, RNA/DNA/protein/ligand/macrocycle complexes).
      * Declared-role checks (`binder_chain`, closure, chirality, receptor conservation, interface)
        run ONLY when roles are explicitly declared; undeclared structures OMIT `binder_chain`
        entirely rather than fabricating `"A"`.
      * Multi-representation reconciliation within an `ObservationGroup` produces ONE canonical
        observation (eliminating `.cif`+`.pdb` clash double-counting) while surfacing cross-format
        differences (e.g. `ATP` vs `LIG`) in `representation_discrepancies`.
      * Distinct producer-declared identities sharing identical file bytes remain separate
        observations and are explicitly recorded in `identical_byte_collisions`.
      * Steric clashes are surfaced honestly in top-level `observations_summary` without blocking
        generation jobs.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

import gx_bio_entity as gbe

VERIFIER_ID_V3 = "org.gx.bio.structure_verifier/3"
OPERATOR_VERSION_V3 = "org.gx.bio-verifier/3.0.0"
VERIFIER_ID_V4 = "org.gx.bio.structure_verifier/4"
OPERATOR_VERSION_V4 = "org.gx.bio-verifier/3.1.0"
MULTICHAIN_ENTITY_DIGEST_VERSION = "gx.multichain_entity_digest/1"

_STRUCT_SUFFIXES = (".cif.gz", ".mmcif.gz", ".cif", ".mmcif", ".pdb.gz", ".pdb")
_SEED_SAMPLE_RE = re.compile(
    r"^(?P<prefix>.+?)_seed-(?P<seed>[^_/]+)_sample-(?P<sample>[^_/]+)_model\.(?:cif|mmcif|pdb)(?:\.gz)?$",
    re.IGNORECASE,
)
_TOP_MODEL_RE = re.compile(
    r"^(?P<prefix>.+?)_model\.(?:cif|mmcif|pdb)(?:\.gz)?$",
    re.IGNORECASE,
)
_PROTENIX_PATH_RE = re.compile(
    r"(?:^|/)structures/(?P<entry>[^/]+)/seed_(?P<seed>[^/]+)/.+?_sample_(?P<sample>\d+)\.(?:cif|mmcif|pdb)(?:\.gz)?$",
    re.IGNORECASE,
)
_POLYMER_ALIASES = {
    "protein": "protein",
    "proteinchain": "protein",
    "peptide": "protein",
    "peptide_l": "protein",
    "peptide_d": "protein",
    "cyclic_peptide": "protein",
    "macrocycle": "protein",
    "rna": "rna",
    "rnasequence": "rna",
    "rnachain": "rna",
    "dna": "dna",
    "dnasequence": "dna",
    "dnachain": "dna",
}


@dataclass(frozen=True)
class ExpectedEntityDecl:
    """Single declared molecular entity expected in an observation's coordinates."""

    chain_ids: tuple[str, ...]
    entity_kind: str  # "polymer" | "ligand"
    polymer_type: str | None = None  # "protein" | "rna" | "dna" | None
    sequence: str | None = None
    ccd_codes: tuple[str, ...] = ()
    smiles: str | None = None
    source_chain_id: str | None = None
    sequence_scheme: str | None = None
    mapping_explicit: bool = False


@dataclass(frozen=True)
class RepresentationItem:
    """One staged coordinate artifact representing an observation."""

    output_name: str
    path: Path | None
    declared_sha256: str
    staged_sha256: str
    declared_format: str | None = None
    is_summary_alias: bool = False
    alias_prefix: str | None = None


@dataclass(frozen=True)
class ObservationGroup:
    """Producer-declared unit of scientific observation normalized across input formats."""

    group_key: str
    member_id: str
    evaluation_id: str
    representations: tuple[RepresentationItem, ...]
    declared_binder_chains: tuple[str, ...] = ()
    declared_receptor_chains: tuple[str, ...] = ()
    expected_entities: tuple[ExpectedEntityDecl, ...] = ()
    declared_chemistry: str = "linear"
    declared_chemical_confirmed: bool | None = None
    declared_comp_ids: tuple[str, ...] | None = None
    producer_member_verdict: str | None = None
    stage: str = ""
    eval_role: str = ""
    missing_declared_sequences: tuple[str, ...] = ()
    declared_chain_sequences: tuple[tuple[str, str], ...] = ()
    declaration_contradictions: tuple[str, ...] = ()
    independence_unproven: bool = False
    is_summary_alias_group: bool = False
    alias_prefix: str | None = None


@dataclass(frozen=True)
class AdapterOutput:
    """Uniform handoff contract emitted by Stage A adapters into the single Stage B core."""

    input_mode: str
    groups: tuple[ObservationGroup, ...]
    schema_validation: dict[str, Any]
    layer2_model_actual_read: dict[str, Any]
    cohort_output_name: str | None = None
    cohort_sha256: str | None = None
    request_present: bool = False
    candidate_count: int | None = None


def _norm_rel(path_str: str) -> str:
    return str(path_str or "").replace("\\", "/").lstrip("./")


def _is_structure_path(name: str) -> bool:
    low = _norm_rel(name).lower()
    return any(low.endswith(ext) for ext in _STRUCT_SUFFIXES)


def _format_from_name(name: str) -> str | None:
    low = _norm_rel(name).lower()
    if low.endswith((".cif", ".cif.gz", ".mmcif", ".mmcif.gz")):
        return "mmcif"
    if low.endswith((".pdb", ".pdb.gz")):
        return "pdb"
    return None


def _clean_ccd_list(raw: Any) -> tuple[str, ...]:
    vals: list[str] = []
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        items = []
    for item in items:
        s = str(item or "").strip().upper()
        if not s:
            continue
        if s.startswith("CCD_"):
            s = s[4:]
        if s and s not in vals:
            vals.append(s)
    return tuple(vals)


def _clean_chain_ids(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        s = raw.strip()
        return (s,) if s else ()
    if isinstance(raw, (list, tuple)):
        out = [str(x).strip() for x in raw if str(x).strip()]
        return tuple(dict.fromkeys(out))
    return ()


def _find_staged(
    staged_files: Mapping[str, tuple[Path, str]],
    rel_path: str,
    *,
    expected_sha: str = "",
) -> tuple[str | None, Path | None, str | None]:
    norm = _norm_rel(rel_path)
    if norm and norm in staged_files:
        p, sha = staged_files[norm]
        return norm, Path(p), str(sha)
    if norm:
        for k, (p, sha) in staged_files.items():
            kn = _norm_rel(k)
            if kn == norm or kn.endswith("/" + norm):
                return k, Path(p), str(sha)
    if expected_sha:
        low = expected_sha.strip().lower()
        for k, (p, sha) in staged_files.items():
            if str(sha).strip().lower() == low:
                return k, Path(p), str(sha)
    return None, None, None


# ---------------------------------------------------------------------------
# Stage A — Adapter A (gx.candidate_cohort/4) & Adapter B (native structures)
# ---------------------------------------------------------------------------


def _expected_from_target_spec(
    target_spec: Mapping[str, Any] | None,
    *,
    receptor_chains: Sequence[str],
    target_chain_map: Mapping[str, Any] | None,
    selected_target_chain: str | None = None,
) -> list[ExpectedEntityDecl]:
    if not isinstance(target_spec, Mapping):
        return []
    raw_entities = (
        target_spec.get("target_entities")
        or target_spec.get("entities")
        or target_spec.get("receptors")
        or ()
    )
    if not isinstance(raw_entities, Sequence) or isinstance(raw_entities, (str, bytes)):
        return []
    non_binder_entities = [
        ent for ent in raw_entities
        if isinstance(ent, Mapping) and str(ent.get("role") or "").strip().lower() != "binder"
    ]
    all_spec_entity_cids = {
        str(ent.get("chain") or ent.get("chain_id") or ent.get("id") or "").strip()
        for ent in raw_entities
        if isinstance(ent, Mapping) and str(ent.get("chain") or ent.get("chain_id") or ent.get("id") or "").strip()
    }
    sel_tc = str(selected_target_chain or "").strip()
    if sel_tc:
        # When frozen job admission explicitly authorizes a single target chain (e.g. antigen_chain='C'
        # on a multi-target TargetSpec), scope target-role entities strictly to that authorized chain.
        matched_sel = [
            ent for ent in non_binder_entities
            if str(ent.get("role") or "").strip().lower() in ("target", "receptor", "antigen")
            and str(ent.get("chain") or ent.get("chain_id") or ent.get("id") or "").strip() == sel_tc
        ]
        if matched_sel:
            non_binder_entities = [
                ent for ent in non_binder_entities
                if str(ent.get("role") or "").strip().lower() not in ("target", "receptor", "antigen")
                or str(ent.get("chain") or ent.get("chain_id") or ent.get("id") or "").strip() == sel_tc
            ]
    target_role_entities = [
        ent for ent in non_binder_entities
        if str(ent.get("role") or "").strip().lower() in ("target", "receptor", "antigen")
    ]
    rec_list = [str(c).strip() for c in receptor_chains if str(c).strip()]
    tmap = {str(k).strip(): str(v).strip() for k, v in (target_chain_map or {}).items() if str(k).strip() and str(v).strip()}
    rev_tmap: dict[str, set[str]] = {}
    for src_k, dst_v in tmap.items():
        rev_tmap.setdefault(dst_v, set()).add(src_k)
    out: list[ExpectedEntityDecl] = []
    for ent in non_binder_entities:
        raw_role = str(ent.get("role") or "").strip().lower()
        is_target_role = raw_role in ("target", "receptor", "antigen")
        raw_type = str(ent.get("molecule") or ent.get("type") or ent.get("entity_kind") or ent.get("polymer_type") or "").strip().lower()
        raw_cid = str(ent.get("chain") or ent.get("chain_id") or ent.get("id") or "").strip()
        raw_scheme = str(ent.get("sequence_scheme") or "").strip().lower() or None
        other_spec_cids = all_spec_entity_cids - ({raw_cid} if raw_cid else set())
        if raw_cid in tmap:
            mapped_cid = tmap[raw_cid]
            is_explicit = bool(mapped_cid and mapped_cid in rec_list)
        else:
            conflict_by = rev_tmap.get(raw_cid, set()) & other_spec_cids
            mapped_cid = raw_cid
            is_explicit = bool(raw_cid and raw_cid in rec_list and not conflict_by)
        if rec_list and not is_explicit:
            # Never pair multiple receptors by array position, and NEVER infer raw_cid onto an output
            # chain already explicitly claimed by a DIFFERENT TargetSpec entity in target_chain_map!
            if len(rec_list) == 1 and (len(non_binder_entities) == 1 or (is_target_role and len(target_role_entities) == 1)):
                only_out = rec_list[0]
                conflict_only = rev_tmap.get(only_out, set()) & other_spec_cids
                if not conflict_only:
                    mapped_cid = only_out
        chain_ids = (mapped_cid,) if mapped_cid else ()
        if raw_type in ("ligand", "ion", "small_molecule", "cofactor", "ccd"):
            ccds = _clean_ccd_list(ent.get("ccd_codes") or ent.get("ccd") or ent.get("comp_id"))
            smiles = str(ent.get("smiles") or "").strip() or None
            out.append(ExpectedEntityDecl(
                chain_ids=chain_ids,
                entity_kind="ligand",
                ccd_codes=ccds,
                smiles=smiles,
                source_chain_id=raw_cid or None,
                sequence_scheme=raw_scheme,
                mapping_explicit=is_explicit,
            ))
        else:
            pt = _POLYMER_ALIASES.get(raw_type)
            seq = str(ent.get("sequence") or "").strip().upper() or None
            if pt or seq:
                out.append(ExpectedEntityDecl(
                    chain_ids=chain_ids,
                    entity_kind="polymer",
                    polymer_type=pt,
                    sequence=seq,
                    source_chain_id=raw_cid or None,
                    sequence_scheme=raw_scheme,
                    mapping_explicit=is_explicit,
                ))
    return out


def _adapt_candidate_cohort(
    *,
    cohort_name: str,
    cohort_path: Path,
    cohort_sha: str,
    staged_files: Mapping[str, tuple[Path, str]],
    target_spec: Mapping[str, Any] | None,
    evaluation_criteria: Mapping[str, Any] | None,
    contract_schemas: Mapping[str, Any] | None,
    reference_structure_path: str | Path | None = None,
    selected_target_chain: str | None = None,
    plural_mode: bool = False,
) -> AdapterOutput:
    from .verify_cli import _iter_member_records, _validate_official_cohort_v4

    parse_errors: list[str] = []
    try:
        cohort = json.loads(cohort_path.read_text(encoding="utf-8"))
    except Exception as exc:
        parse_errors.append(f"invalid_cohort_json:{exc}")
        cohort = {}

    if parse_errors:
        schema_validation = {
            "valid": False,
            "checked": True,
            "checked_count": 1,
            "schema_id": "gx.candidate_cohort/4",
            "schema_sha256": None,
            "validator": "json.loads",
            "errors": parse_errors,
        }
    else:
        schema_validation = _validate_official_cohort_v4(
            cohort,
            contract_schemas=contract_schemas,
            require_full_schema=True,
        )

    stage = str(
        cohort.get("stage")
        or cohort.get("eval_role")
        or ((cohort.get("produced_by") or {}).get("model_identity") or {}).get("stage_role")
        or ""
    ).strip() if isinstance(cohort, dict) else ""
    candidates = cohort.get("candidates") if isinstance(cohort, dict) and isinstance(cohort.get("candidates"), list) else []
    topo_cfg = gbe.extract_chemistry_and_thresholds(target_spec, evaluation_criteria)
    default_chem = str(topo_cfg["chemistry"] or "linear")
    top_cm = cohort.get("chain_mapping") if isinstance(cohort, dict) and isinstance(cohort.get("chain_mapping"), Mapping) else {}

    # Group strictly by producer-declared identity (evaluation_id, falling back to member_id).
    # NEVER key by comp_id and NEVER collapse distinct evaluation_ids by file bytes.
    ref_poly_info: dict[str, dict[str, Any]] = {}
    if plural_mode and reference_structure_path:
        rp = Path(reference_structure_path)
        if rp.is_file():
            try:
                ref_poly_info = gbe.extract_structure_polymer_sequences(rp)
            except Exception:
                ref_poly_info = {}

    def _ref_seq_variants(cid: str) -> tuple[str, str]:
        info = ref_poly_info.get(cid) or {}
        return (str(info.get("deposited") or "").strip().upper(), str(info.get("observed") or "").strip().upper())

    def _rseq_matches_ref_target(
        rseq: str,
        *,
        dep_seq: str,
        obs_seq: str,
        seq_scheme: str | None,
        ref_cid: str | None = None,
    ) -> bool:
        if not rseq:
            return False
        info = ref_poly_info.get(ref_cid or "") or {}
        has_dep = bool(info.get("has_deposited"))
        if dep_seq and rseq == dep_seq:
            return True
        if obs_seq and rseq == obs_seq:
            return True
        from .target_spec import _align_observed_to_declared

        def _contiguous_dep_match(dep_sub: str, cand_super: str) -> bool:
            """Check exact contiguous containment where ONLY deposited 'X' acts as wildcard."""
            if not dep_sub or len(dep_sub) > len(cand_super):
                return False
            n = len(dep_sub)
            return any(
                all(d == "X" or d == c for d, c in zip(dep_sub, cand_super[i:i + n]))
                for i in range(len(cand_super) - n + 1)
            )

        def _contiguous_cand_in_dep(cand_sub: str, dep_super: str) -> bool:
            """Check exact contiguous containment of candidate mature sequence inside longer deposited construct."""
            if not cand_sub or len(cand_sub) > len(dep_super):
                return False
            n = len(cand_sub)
            return any(
                all(d == "X" or d == c for c, d in zip(cand_sub, dep_super[i:i + n]))
                for i in range(len(dep_super) - n + 1)
            )

        if has_dep and dep_seq:
            # Deposited polymer sequence (mmCIF _entity_poly_seq / PDB SEQRES) is AUTHORITATIVE,
            # including positions lacking crystal coordinates (e.g. C63). NEVER drop back to obs_seq
            # alone and ignore a known deposited discrepancy!
            if seq_scheme in ("construct_full_length", "mature"):
                if len(rseq) > len(dep_seq):
                    return _contiguous_dep_match(dep_seq, rseq)
                if len(obs_seq) < len(rseq) < len(dep_seq):
                    lbls = info.get("label_seqs")
                    auths = info.get("author_nums")
                    return (
                        _contiguous_cand_in_dep(rseq, dep_seq)
                        and _align_observed_to_declared(
                            obs_seq,
                            rseq,
                            obs_label_seqs=lbls if isinstance(lbls, list) else None,
                            obs_author_nums=auths if isinstance(auths, list) else None,
                        ) is not None
                    )
            return False

        if obs_seq and len(rseq) > len(obs_seq):
            # Stripped structure lacking _entity_poly_seq / SEQRES: allow gap-filling ONLY under
            # construct_full_length/mature or explicit coordinate numbering gap, checked via numbering!
            lbls = info.get("label_seqs")
            auths = info.get("author_nums")
            has_coord_gap = False
            if isinstance(lbls, list) and len(lbls) == len(obs_seq) and all(v is not None for v in lbls):
                li = [int(v) for v in lbls]
                if all(li[i] < li[i + 1] for i in range(len(li) - 1)) and (li[-1] - li[0] + 1) > len(obs_seq):
                    has_coord_gap = True
            if not has_coord_gap and isinstance(auths, list) and len(auths) == len(obs_seq) and all(ic == "" for _, ic in auths):
                ai = [int(n) for n, _ in auths]
                if all(ai[i] < ai[i + 1] for i in range(len(ai) - 1)) and (ai[-1] - ai[0] + 1) > len(obs_seq):
                    has_coord_gap = True
            if seq_scheme in ("construct_full_length", "mature") or has_coord_gap:
                return _align_observed_to_declared(
                    obs_seq,
                    rseq,
                    obs_label_seqs=lbls if isinstance(lbls, list) else None,
                    obs_author_nums=auths if isinstance(auths, list) else None,
                ) is not None
        return False

    def _collect_current_step_role_signals(
        coh_doc: Mapping[str, Any] | Any,
        c_doc: Mapping[str, Any],
        m_doc: Mapping[str, Any],
    ) -> set[str]:
        sigs: list[Any] = []
        if isinstance(coh_doc, Mapping):
            sigs.append(coh_doc.get("stage"))
            sigs.append(coh_doc.get("eval_role"))
            sigs.append(((coh_doc.get("produced_by") or {}).get("model_identity") or {}).get("stage_role"))
            coh_lin = coh_doc.get("lineage_chain")
            if isinstance(coh_lin, list) and coh_lin and isinstance(coh_lin[-1], Mapping):
                sigs.append(coh_lin[-1].get("stage_role"))
        for node in (c_doc, m_doc):
            if not isinstance(node, Mapping):
                continue
            sigs.append(node.get("eval_role"))
            ev_lin = node.get("evaluation_lineage")
            if isinstance(ev_lin, Mapping):
                sigs.append(ev_lin.get("stage"))
                ev_lc = ev_lin.get("lineage_chain")
                if isinstance(ev_lc, list) and ev_lc and isinstance(ev_lc[-1], Mapping):
                    sigs.append(ev_lc[-1].get("stage_role"))
            node_lc = node.get("lineage_chain")
            if isinstance(node_lc, list) and node_lc and isinstance(node_lc[-1], Mapping):
                sigs.append(node_lc[-1].get("stage_role"))
        return {rf for rf in (gbe.normalize_eval_role_family(v) for v in sigs) if rf}

    def _collect_receptor_sources(
        cm_resolved: Mapping[str, Any],
        rec_cids: Sequence[str],
    ) -> dict[str, set[str]]:
        """Collect ALL explicit source chains claimed for each output receptor chain across forward & reverse maps."""
        rec_set = {str(c).strip() for c in rec_cids if str(c).strip()}
        out_srcs: dict[str, set[str]] = {c: set() for c in rec_set}
        for map_key in ("target_chain_map", "effective_target_chain_map"):
            mp = cm_resolved.get(map_key)
            if isinstance(mp, Mapping):
                for src_k, dst_v in mp.items():
                    sk = str(src_k).strip()
                    dv = str(dst_v).strip()
                    if sk and dv in rec_set:
                        out_srcs.setdefault(dv, set()).add(sk)
        smap = cm_resolved.get("source_chain_map")
        if isinstance(smap, Mapping):
            for out_k, src_v in smap.items():
                ok = str(out_k).strip()
                sv = str(src_v).strip()
                if ok in rec_set and sv:
                    out_srcs.setdefault(ok, set()).add(sv)
        return out_srcs

    grouped_order: list[str] = []
    grouped_reps: dict[str, list[RepresentationItem]] = {}
    grouped_meta: dict[str, dict[str, Any]] = {}
    seen_rep_names: dict[str, set[str]] = {}

    for cand in candidates:
        if not isinstance(cand, Mapping):
            continue
        cand_seq = str(cand.get("sequence") or "").strip().upper() or None
        raw_pt = str(
            cand.get("polymer_type")
            or (cohort.get("conditioning_applied") or {}).get("polymer_type")
            or ""
        ).strip().lower()
        reconcile_pt = _POLYMER_ALIASES.get(raw_pt) or (raw_pt or None)
        raw_cand_chem = str(cand.get("chemistry") or "").strip().lower()
        cand_chem = (
            default_chem
            if default_chem in gbe.KNOWN_CYCLIC_CHEMISTRIES
            else (raw_cand_chem if raw_cand_chem in gbe.KNOWN_CYCLIC_CHEMISTRIES else default_chem)
        )

        for mrec in _iter_member_records(cand):
            mid = str(mrec.get("member_id") or "").strip()
            eval_id = str(mrec.get("evaluation_id") or mid).strip()
            if not eval_id:
                continue
            st_meta = mrec["structure"]
            rel = str(
                st_meta.get("path")
                or st_meta.get("artifact_ref")
                or st_meta.get("rel_path")
                or st_meta.get("file")
                or ""
            )
            declared_sha = str(st_meta.get("sha256") or "")
            out_name, fpath, staged_sha = _find_staged(staged_files, rel, expected_sha=declared_sha)
            rep_name = out_name or _norm_rel(rel)
            if not rep_name:
                continue

            group_key = eval_id
            if group_key not in grouped_reps:
                grouped_order.append(group_key)
                grouped_reps[group_key] = []
                seen_rep_names[group_key] = set()

                expected: list[ExpectedEntityDecl] = []
                missing_seq_decls: list[str] = []
                decl_contradictions: list[str] = []
                decl_chain_seqs: dict[str, str] = {}
                rec_sources_init: dict[str, set[str]] = {}
                if plural_mode:
                    resolved_cm = gbe.resolve_cohort_member_chain_mapping(cohort, cand, mrec)
                    binder_chains = tuple(resolved_cm["binder_chains"])
                    rec_chains = tuple(resolved_cm["receptor_chains"])
                    decl_chain_seqs = dict(resolved_cm["chain_sequences"])
                    decl_contradictions.extend(resolved_cm["contradictions"])
                    rec_sources_init = _collect_receptor_sources(resolved_cm, rec_chains)

                    eff_tmap = resolved_cm.get("effective_target_chain_map") or resolved_cm["target_chain_map"] or None
                    ts_expected = _expected_from_target_spec(
                        target_spec,
                        receptor_chains=rec_chains,
                        target_chain_map=eff_tmap,
                        selected_target_chain=selected_target_chain,
                    )
                    ts_by_chain: dict[str, ExpectedEntityDecl] = {}
                    for d in ts_expected:
                        for dc in d.chain_ids:
                            prev = ts_by_chain.get(dc)
                            if prev is not None and (
                                prev.entity_kind != d.entity_kind
                                or prev.sequence != d.sequence
                                or prev.ccd_codes != d.ccd_codes
                            ):
                                decl_contradictions.append(f"ambiguous_target_spec_chain_mapping:{dc}")
                            else:
                                ts_by_chain[dc] = d
                    if ts_expected and not rec_chains:
                        missing_seq_decls.append("receptor:missing_receptor_chains")

                    # Single unified frozen TargetSpec + reference-structure reconciliation (covers BOTH
                    # explicit AND inferred mappings, distinguishes missing crystallographic density via
                    # deposited polymer full_sequence, and prevents broken frozen binders masquerading as targets!).
                    if isinstance(target_spec, Mapping):
                        frozen_binder_cids: set[str] = set()
                        frozen_binder_seqs: set[str] = set()
                        all_known_target_refs: list[tuple[str, str, str | None, str]] = []
                        for ent in (target_spec.get("entities") or ()):
                            if not isinstance(ent, Mapping):
                                continue
                            erole = str(ent.get("role") or "").strip().lower()
                            ecid = str(ent.get("chain") or ent.get("chain_id") or ent.get("id") or "").strip()
                            eseq = str(ent.get("sequence") or "").strip().upper()
                            escheme = str(ent.get("sequence_scheme") or "").strip().lower() or None
                            dep_s, obs_s = _ref_seq_variants(ecid)
                            if erole == "binder":
                                if ecid:
                                    frozen_binder_cids.add(ecid)
                                for bseq_cand in (eseq, dep_s, obs_s):
                                    if bseq_cand:
                                        frozen_binder_seqs.add(bseq_cand)
                            elif ecid:
                                if eseq or dep_s or obs_s:
                                    all_known_target_refs.append((eseq or dep_s, eseq or obs_s, escheme, ecid))
                        for rcid in rec_chains:
                            if rcid in binder_chains:
                                continue
                            rseq = decl_chain_seqs.get(rcid) or ""
                            ts_decl_rc = ts_by_chain.get(rcid)
                            src_cid = ts_decl_rc.source_chain_id if ts_decl_rc is not None else None
                            ts_seq_rc = (ts_decl_rc.sequence or "").strip().upper() if ts_decl_rc is not None else ""
                            scheme_rc = ts_decl_rc.sequence_scheme if ts_decl_rc is not None else None
                            dep_ref, obs_ref = _ref_seq_variants(src_cid) if src_cid else ("", "")

                            # Check sequence identity against the SINGLE resolved target source (explicit OR inferred!)
                            has_ref_evidence = bool(ts_seq_rc or dep_ref or obs_ref)
                            if ts_seq_rc:
                                seq_confirmed_target = bool(rseq and rseq == ts_seq_rc)
                            elif dep_ref or obs_ref:
                                seq_confirmed_target = _rseq_matches_ref_target(
                                    rseq, dep_seq=dep_ref, obs_seq=obs_ref, seq_scheme=scheme_rc, ref_cid=src_cid
                                )
                            else:
                                seq_confirmed_target = bool(
                                    rseq and any(
                                        _rseq_matches_ref_target(rseq, dep_seq=d_s, obs_seq=o_s, seq_scheme=sc, ref_cid=ec)
                                        for d_s, o_s, sc, ec in all_known_target_refs
                                    )
                                )

                            if has_ref_evidence and rseq and not seq_confirmed_target:
                                exp_len = len(ts_seq_rc or dep_ref or obs_ref)
                                decl_contradictions.append(
                                    f"target_spec_receptor_mismatch:{rcid}:declared={len(rseq)},expected={exp_len}"
                                )
                            if rseq and rseq in frozen_binder_seqs and not seq_confirmed_target:
                                decl_contradictions.append(f"target_spec_binder_reclassified_as_receptor:{rcid}")
                                continue
                            if seq_confirmed_target:
                                continue
                            if ts_decl_rc is not None and ts_decl_rc.mapping_explicit and not (rseq and rseq in frozen_binder_seqs):
                                continue
                            if rcid in frozen_binder_cids:
                                decl_contradictions.append(f"target_spec_binder_reclassified_as_receptor:{rcid}")

                    # Binder chains: affirmative producer-declared sequences ONLY (NEVER backfilled from target_spec!).
                    for bcid in binder_chains:
                        bseq = decl_chain_seqs.get(bcid) or (cand_seq if len(binder_chains) == 1 else "")
                        if bseq:
                            decl_chain_seqs[bcid] = bseq
                            expected.append(ExpectedEntityDecl(
                                chain_ids=(bcid,),
                                entity_kind="polymer",
                                polymer_type=reconcile_pt or "protein",
                                sequence=bseq,
                            ))
                        else:
                            missing_seq_decls.append(f"binder:{bcid}")

                    # Receptor chains: frozen target_spec sequence is authoritative and CANNOT be overridden by producer!
                    handled_ts_chains: set[str] = set()
                    for rcid in rec_chains:
                        ts_decl = ts_by_chain.get(rcid)
                        if ts_decl is not None and ts_decl.entity_kind == "ligand":
                            expected.append(ts_decl)
                            handled_ts_chains.add(rcid)
                            continue
                        prod_rseq = decl_chain_seqs.get(rcid) or ""
                        ts_rseq = (ts_decl.sequence or "").strip().upper() if ts_decl is not None else ""
                        if ts_rseq:
                            if prod_rseq and prod_rseq != ts_rseq:
                                decl_contradictions.append(
                                    f"target_spec_receptor_mismatch:{rcid}:declared={len(prod_rseq)},expected={len(ts_rseq)}"
                                )
                            decl_chain_seqs[rcid] = ts_rseq
                            expected.append(ExpectedEntityDecl(
                                chain_ids=(rcid,),
                                entity_kind="polymer",
                                polymer_type=(ts_decl.polymer_type if ts_decl is not None and ts_decl.polymer_type else "protein"),
                                sequence=ts_rseq,
                            ))
                            handled_ts_chains.add(rcid)
                        elif prod_rseq:
                            expected.append(ExpectedEntityDecl(
                                chain_ids=(rcid,),
                                entity_kind="polymer",
                                polymer_type=(ts_decl.polymer_type if ts_decl is not None and ts_decl.polymer_type else "protein"),
                                sequence=prod_rseq,
                            ))
                            handled_ts_chains.add(rcid)
                        else:
                            missing_seq_decls.append(f"receptor:{rcid}")
                            handled_ts_chains.add(rcid)

                    for d in ts_expected:
                        if not d.chain_ids or not set(d.chain_ids).issubset(handled_ts_chains):
                            expected.append(d)

                    if not binder_chains and (cand_seq or reconcile_pt):
                        expected.append(ExpectedEntityDecl(
                            chain_ids=(),
                            entity_kind="polymer",
                            polymer_type=reconcile_pt,
                            sequence=cand_seq,
                        ))
                else:
                    cm = dict(top_cm)
                    cm.update(mrec.get("chain_mapping") or {})
                    raw_binder = cm.get("binder_chain") or cand.get("binder_chain")
                    binder_chains = _clean_chain_ids(raw_binder)
                    rec_chains = _clean_chain_ids(cm.get("receptor_chains"))
                    if binder_chains and (cand_seq or reconcile_pt):
                        expected.append(ExpectedEntityDecl(
                            chain_ids=binder_chains,
                            entity_kind="polymer",
                            polymer_type=reconcile_pt,
                            sequence=cand_seq,
                        ))
                    elif not binder_chains and (cand_seq or reconcile_pt):
                        expected.append(ExpectedEntityDecl(
                            chain_ids=(),
                            entity_kind="polymer",
                            polymer_type=reconcile_pt,
                            sequence=cand_seq,
                        ))
                    expected.extend(
                        _expected_from_target_spec(
                            target_spec,
                            receptor_chains=rec_chains,
                            target_chain_map=cm.get("target_chain_map") if isinstance(cm.get("target_chain_map"), Mapping) else None,
                        )
                    )

                chem_meta = mrec.get("chemical_identity") if isinstance(mrec.get("chemical_identity"), Mapping) else {}
                comp_ids = tuple(str(x) for x in chem_meta["comp_ids"]) if isinstance(chem_meta.get("comp_ids"), list) else None
                verdict_meta = mrec.get("verdict")
                prod_verdict = (
                    str(verdict_meta.get("status") or "").strip().upper() or None
                    if isinstance(verdict_meta, Mapping)
                    else None
                )
                role_families = _collect_current_step_role_signals(cohort, cand, mrec)
                if plural_mode and len(role_families) > 1:
                    decl_contradictions.append(f"conflicting_eval_role:{','.join(sorted(role_families))}")
                    eff_eval_role = "candidate_eval"
                elif role_families == {"generation"}:
                    eff_eval_role = "generation"
                elif "evaluation" in role_families:
                    eff_eval_role = "candidate_eval"
                else:
                    eff_eval_role = str(cand.get("eval_role") or cohort.get("eval_role") or stage or "").strip().lower()
                grouped_meta[group_key] = {
                    "member_id": mid or eval_id,
                    "evaluation_id": eval_id,
                    "declared_binder_chains": binder_chains,
                    "declared_receptor_chains": rec_chains,
                    "expected_entities": tuple(expected),
                    "declared_chemistry": cand_chem if cand_chem in gbe.KNOWN_CYCLIC_CHEMISTRIES or cand_chem == "linear" else default_chem,
                    "declared_chemical_confirmed": chem_meta.get("confirmed") if "confirmed" in chem_meta else None,
                    "declared_comp_ids": comp_ids,
                    "producer_member_verdict": prod_verdict,
                    "stage": stage,
                    "eval_role": eff_eval_role,
                    "role_families": set(role_families),
                    "receptor_sources": rec_sources_init,
                    "missing_declared_sequences": tuple(missing_seq_decls),
                    "declared_chain_sequences": tuple(sorted(decl_chain_seqs.items())),
                    "declaration_contradictions": tuple(dict.fromkeys(decl_contradictions)),
                }
            elif plural_mode:
                # Re-validate subsequent member/conformer records sharing the same evaluation_id using the
                # EXACT SAME role collector & chain merger so sparse lineage or receptor-provenance conflicts
                # on conformers can NEVER slip through!
                alt_cm = gbe.resolve_cohort_member_chain_mapping(cohort, cand, mrec)
                gm = grouped_meta[group_key]
                alt_contradictions = list(gm.get("declaration_contradictions", ()))
                alt_contradictions.extend(alt_cm["contradictions"])
                if (
                    tuple(alt_cm["binder_chains"]) != gm["declared_binder_chains"]
                    or tuple(alt_cm["receptor_chains"]) != gm["declared_receptor_chains"]
                ):
                    alt_contradictions.append(f"conflicting_member_roles:{group_key}")
                primary_seqs = dict(gm.get("declared_chain_sequences", ()))
                for ck, cv in alt_cm["chain_sequences"].items():
                    if ck in primary_seqs and primary_seqs[ck] != cv:
                        alt_contradictions.append(f"conflicting_member_chain_sequence:{ck}")
                alt_rec_srcs = _collect_receptor_sources(alt_cm, gm["declared_receptor_chains"])
                gm_rec_srcs = gm.setdefault("receptor_sources", {})
                for rcid, srcs in alt_rec_srcs.items():
                    gm_rec_srcs.setdefault(rcid, set()).update(srcs)
                combined_rfs = set(gm.get("role_families") or set()) | _collect_current_step_role_signals(cohort, cand, mrec)
                gm["role_families"] = combined_rfs
                if len(combined_rfs) > 1:
                    alt_contradictions.append(f"conflicting_member_eval_role:{','.join(sorted(combined_rfs))}")
                    gm["eval_role"] = "candidate_eval"
                if alt_contradictions:
                    gm["declaration_contradictions"] = tuple(dict.fromkeys(alt_contradictions))

            if rep_name in seen_rep_names[group_key]:
                continue
            seen_rep_names[group_key].add(rep_name)
            grouped_reps[group_key].append(RepresentationItem(
                output_name=rep_name,
                path=fpath,
                declared_sha256=declared_sha,
                staged_sha256=str(staged_sha or ""),
                declared_format=str(st_meta.get("format") or _format_from_name(rep_name) or "") or None,
            ))

    # Derive final effective eval_role AND reconcile explicit receptor provenance ONCE per
    # ObservationGroup from the complete union across primary + all conformer records:
    #   - A single output receptor chain CANNOT claim multiple distinct source chains (e.g. {C, S} -> A).
    #   - Under frozen selected_target_chain (e.g. 'S'), ANY explicit claim of a non-selected source
    #     (whether on primary or conformer, alone or alongside 'S') contradicts frozen admission!
    sel_tc_clean = str(selected_target_chain or "").strip()
    for gk in grouped_order:
        gm = grouped_meta[gk]
        rfs = set(gm.get("role_families") or set())
        if len(rfs) > 1:
            gm["eval_role"] = "candidate_eval"
        elif rfs == {"generation"}:
            gm["eval_role"] = "generation"
        elif "evaluation" in rfs:
            gm["eval_role"] = "candidate_eval"
        if plural_mode:
            rec_srcs = gm.get("receptor_sources") or {}
            extra_contras = list(gm.get("declaration_contradictions", ()))
            for rcid, srcs in sorted(rec_srcs.items()):
                if len(srcs) > 1:
                    extra_contras.append(
                        f"conflicting_receptor_source_mapping:{rcid}:sources={','.join(sorted(srcs))}"
                    )
                if sel_tc_clean and srcs and srcs != {sel_tc_clean}:
                    extra_contras.append(
                        f"target_spec_selected_chain_mismatch:{rcid}:mapped_from={','.join(sorted(srcs))},selected={sel_tc_clean}"
                    )
            if extra_contras:
                gm["declaration_contradictions"] = tuple(dict.fromkeys(extra_contras))

    groups = tuple(
        ObservationGroup(
            group_key=gk,
            member_id=grouped_meta[gk]["member_id"],
            evaluation_id=grouped_meta[gk]["evaluation_id"],
            representations=tuple(grouped_reps[gk]),
            declared_binder_chains=grouped_meta[gk]["declared_binder_chains"],
            declared_receptor_chains=grouped_meta[gk]["declared_receptor_chains"],
            expected_entities=grouped_meta[gk]["expected_entities"],
            declared_chemistry=grouped_meta[gk]["declared_chemistry"],
            declared_chemical_confirmed=grouped_meta[gk]["declared_chemical_confirmed"],
            declared_comp_ids=grouped_meta[gk]["declared_comp_ids"],
            producer_member_verdict=grouped_meta[gk]["producer_member_verdict"],
            stage=grouped_meta[gk]["stage"],
            eval_role=grouped_meta[gk].get("eval_role", ""),
            missing_declared_sequences=grouped_meta[gk].get("missing_declared_sequences", ()),
            declared_chain_sequences=grouped_meta[gk].get("declared_chain_sequences", ()),
            declaration_contradictions=grouped_meta[gk].get("declaration_contradictions", ()),
            independence_unproven=False,
        )
        for gk in grouped_order
    )
    return AdapterOutput(
        input_mode="candidate_cohort",
        groups=groups,
        schema_validation=schema_validation,
        layer2_model_actual_read={
            "input_mode": "candidate_cohort",
            "candidate_count": len(candidates),
            "observation_group_count": len(groups),
            "stage": stage,
        },
        cohort_output_name=cohort_name,
        cohort_sha256=cohort_sha,
        request_present=False,
        candidate_count=len(candidates),
    )


def _parse_request_entities_by_entry(request_doc: Any) -> dict[str, tuple[ExpectedEntityDecl, ...]]:
    """Parse structural-prediction request JSONs (single dict or list of entry dicts) by field shape."""
    if request_doc is None:
        return {}
    entries = request_doc if isinstance(request_doc, list) else ([request_doc] if isinstance(request_doc, Mapping) else [])
    by_name: dict[str, tuple[ExpectedEntityDecl, ...]] = {}
    for idx, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("name") or f"entry_{idx}").strip()
        seqs = entry.get("sequences") or ()
        if not isinstance(seqs, list):
            continue
        decls: list[ExpectedEntityDecl] = []
        for item in seqs:
            if not isinstance(item, Mapping):
                continue
            for key, body in item.items():
                if not isinstance(body, Mapping):
                    continue
                lk = str(key).strip().lower()
                cids = _clean_chain_ids(body.get("id"))
                count = int(body.get("count") or 1) if isinstance(body.get("count"), int) and body.get("count") > 0 else 1
                if lk in _POLYMER_ALIASES:
                    pt = _POLYMER_ALIASES[lk]
                    seq = str(body.get("sequence") or "").strip().upper() or None
                    if cids:
                        for cid in cids:
                            decls.append(ExpectedEntityDecl(chain_ids=(cid,), entity_kind="polymer", polymer_type=pt, sequence=seq))
                    else:
                        for _ in range(count):
                            decls.append(ExpectedEntityDecl(chain_ids=(), entity_kind="polymer", polymer_type=pt, sequence=seq))
                elif lk in ("ligand", "ion"):
                    ccds = _clean_ccd_list(body.get("ccdCodes") or body.get("ccd_codes") or body.get("ligand") or body.get("ion"))
                    smiles = str(body.get("smiles") or "").strip() or None
                    if not ccds and isinstance(body.get("ligand"), str) and not body["ligand"].upper().startswith("CCD_"):
                        # Protenix supports raw SMILES directly in `ligand` field when not prefixed by CCD_
                        raw_lig = body["ligand"].strip()
                        if raw_lig and not raw_lig.startswith("FILE_"):
                            smiles = raw_lig
                    if cids:
                        for cid in cids:
                            decls.append(ExpectedEntityDecl(chain_ids=(cid,), entity_kind="ligand", ccd_codes=ccds, smiles=smiles))
                    else:
                        for _ in range(count):
                            decls.append(ExpectedEntityDecl(chain_ids=(), entity_kind="ligand", ccd_codes=ccds, smiles=smiles))
        if decls:
            by_name[name] = tuple(decls)
            by_name.setdefault(name.lower(), tuple(decls))
    return by_name


def _lookup_entry_entities(
    by_entry: Mapping[str, tuple[ExpectedEntityDecl, ...]],
    entry_name: str,
) -> tuple[ExpectedEntityDecl, ...]:
    if not by_entry:
        return ()
    if entry_name in by_entry:
        return by_entry[entry_name]
    low = entry_name.strip().lower()
    if low in by_entry:
        return by_entry[low]
    # Single-entry request unambiguously applies to all predictions in that job
    unique_sets = {v for v in by_entry.values()}
    if len(unique_sets) == 1:
        return next(iter(unique_sets))
    return ()


def _adapt_structure_inference(
    *,
    staged_files: Mapping[str, tuple[Path, str]],
    request_doc: Any,
    target_spec: Mapping[str, Any] | None,
    evaluation_criteria: Mapping[str, Any] | None,
) -> AdapterOutput:
    inf_name, inf_path, _ = _find_staged(staged_files, "inference.json")
    inf_doc: dict[str, Any] | None = None
    inf_errors: list[str] = []
    if inf_path is not None and inf_path.is_file():
        try:
            loaded = json.loads(inf_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                inf_doc = loaded
            else:
                inf_errors.append("inference_json_not_object")
        except Exception as exc:
            inf_errors.append(f"invalid_inference_json:{exc}")

    req_entities_by_entry = _parse_request_entities_by_entry(request_doc)
    topo_cfg = gbe.extract_chemistry_and_thresholds(target_spec, evaluation_criteria)
    default_chem = str(topo_cfg["chemistry"] or "linear")

    # Collect declared predictions from inference.json if present; else fall back to staged structure files
    # with explicit independence_unproven=True.
    raw_items: list[dict[str, Any]] = []
    if inf_doc is not None:
        preds = inf_doc.get("predictions")
        pfiles = inf_doc.get("prediction_files")
        sha_by_path: dict[str, str] = {}
        if isinstance(pfiles, list):
            for pf in pfiles:
                if isinstance(pf, Mapping) and pf.get("path"):
                    sha_by_path[_norm_rel(str(pf["path"]))] = str(pf.get("sha256") or "")

        if isinstance(preds, list) and preds and all(isinstance(x, Mapping) for x in preds):
            for row in preds:
                rel = _norm_rel(str(row.get("cif") or row.get("path") or row.get("structure") or ""))
                if not rel:
                    continue
                entry = str(row.get("entry") or row.get("prediction_id") or inf_doc.get("name") or Path(rel).stem).strip()
                seed = str(row.get("seed") if row.get("seed") is not None else "unknown").strip()
                sample_val = row.get("sample") if row.get("sample") is not None else row.get("rank")
                sample = str(sample_val if sample_val is not None else 0).strip()
                raw_items.append({
                    "rel": rel,
                    "declared_sha": str(row.get("cif_sha256") or row.get("sha256") or sha_by_path.get(rel) or ""),
                    "entry": entry,
                    "seed": seed,
                    "sample": sample,
                    "group_key": f"{entry}::seed={seed}::sample={sample}",
                    "member_id": f"{entry}_seed{seed}_sample{sample}",
                    "is_summary_alias": False,
                    "alias_prefix": None,
                    "independence_unproven": False,
                })
        elif isinstance(pfiles, list) and pfiles or (isinstance(preds, list) and preds):
            path_list = [
                _norm_rel(str(pf["path"]))
                for pf in (pfiles if isinstance(pfiles, list) else ())
                if isinstance(pf, Mapping) and pf.get("path")
            ] or [_norm_rel(str(x)) for x in (preds or ()) if isinstance(x, str) and x.strip()]

            # Detect per-sample prefixes declared inside this inference.json so a top-ranked
            # `<prefix>_model.cif` summary copy is recognized structurally (NOT by byte equality).
            prefixes_with_samples: set[str] = set()
            for rel in path_list:
                m = _SEED_SAMPLE_RE.match(Path(rel).name)
                if m:
                    prefixes_with_samples.add(m.group("prefix").lower())

            default_entry = str(inf_doc.get("name") or "").strip()
            for rel in path_list:
                bname = Path(rel).name
                m_ss = _SEED_SAMPLE_RE.match(bname)
                m_top = _TOP_MODEL_RE.match(bname)
                m_ptx = _PROTENIX_PATH_RE.search(rel)
                if m_ss:
                    prefix, seed, sample = m_ss.group("prefix"), m_ss.group("seed"), m_ss.group("sample")
                    entry = default_entry or prefix
                    raw_items.append({
                        "rel": rel,
                        "declared_sha": sha_by_path.get(rel, ""),
                        "entry": entry,
                        "seed": seed,
                        "sample": sample,
                        "group_key": f"{prefix}::seed={seed}::sample={sample}",
                        "member_id": f"{prefix}_seed{seed}_sample{sample}",
                        "is_summary_alias": False,
                        "alias_prefix": prefix.lower(),
                        "independence_unproven": False,
                    })
                elif m_top and m_top.group("prefix").lower() in prefixes_with_samples:
                    prefix = m_top.group("prefix")
                    entry = default_entry or prefix
                    raw_items.append({
                        "rel": rel,
                        "declared_sha": sha_by_path.get(rel, ""),
                        "entry": entry,
                        "seed": None,
                        "sample": None,
                        "group_key": f"{prefix}::top_summary_copy",
                        "member_id": f"{prefix}__top_summary",
                        "is_summary_alias": True,
                        "alias_prefix": prefix.lower(),
                        "independence_unproven": False,
                    })
                elif m_ptx:
                    entry, seed, sample = m_ptx.group("entry"), m_ptx.group("seed"), m_ptx.group("sample")
                    raw_items.append({
                        "rel": rel,
                        "declared_sha": sha_by_path.get(rel, ""),
                        "entry": entry,
                        "seed": seed,
                        "sample": sample,
                        "group_key": f"{entry}::seed={seed}::sample={sample}",
                        "member_id": f"{entry}_seed{seed}_sample{sample}",
                        "is_summary_alias": False,
                        "alias_prefix": entry.lower(),
                        "independence_unproven": False,
                    })
                else:
                    stem = Path(rel).stem
                    entry = default_entry or stem
                    raw_items.append({
                        "rel": rel,
                        "declared_sha": sha_by_path.get(rel, ""),
                        "entry": entry,
                        "seed": None,
                        "sample": None,
                        "group_key": f"inference:{rel}",
                        "member_id": stem,
                        "is_summary_alias": False,
                        "alias_prefix": None,
                        "independence_unproven": False,
                    })

    # Fallback: bare staged structure files when no inference.json predictions were found
    if not raw_items:
        for out_name in sorted(staged_files.keys()):
            if not _is_structure_path(out_name):
                continue
            raw_items.append({
                "rel": _norm_rel(out_name),
                "declared_sha": "",
                "entry": Path(out_name).stem,
                "seed": None,
                "sample": None,
                "group_key": f"staged:{_norm_rel(out_name)}",
                "member_id": Path(out_name).stem,
                "is_summary_alias": False,
                "alias_prefix": None,
                # No cohort or inference index links these files -> independence explicitly unproven!
                "independence_unproven": True,
            })

    # Group strictly by producer-declared group_key (preserves multi-format files under same ID if any)
    grouped_order: list[str] = []
    grouped_reps: dict[str, list[RepresentationItem]] = {}
    grouped_info: dict[str, dict[str, Any]] = {}
    seen_rep_names: dict[str, set[str]] = {}

    for item in raw_items:
        gk = item["group_key"]
        out_name, fpath, staged_sha = _find_staged(staged_files, item["rel"], expected_sha=item["declared_sha"])
        rep_name = out_name or item["rel"]
        if gk not in grouped_reps:
            grouped_order.append(gk)
            grouped_reps[gk] = []
            seen_rep_names[gk] = set()
            expected = _lookup_entry_entities(req_entities_by_entry, item["entry"])
            grouped_info[gk] = {
                "member_id": item["member_id"],
                "evaluation_id": gk,
                "expected_entities": expected,
                "independence_unproven": bool(item["independence_unproven"]),
                "is_summary_alias": bool(item["is_summary_alias"]),
                "alias_prefix": item["alias_prefix"],
            }
        if rep_name in seen_rep_names[gk]:
            continue
        seen_rep_names[gk].add(rep_name)
        grouped_reps[gk].append(RepresentationItem(
            output_name=rep_name,
            path=fpath,
            declared_sha256=item["declared_sha"],
            staged_sha256=str(staged_sha or ""),
            declared_format=_format_from_name(rep_name),
            is_summary_alias=bool(item["is_summary_alias"]),
            alias_prefix=item["alias_prefix"],
        ))

    groups = tuple(
        ObservationGroup(
            group_key=gk,
            member_id=grouped_info[gk]["member_id"],
            evaluation_id=grouped_info[gk]["evaluation_id"],
            representations=tuple(grouped_reps[gk]),
            declared_binder_chains=(),
            declared_receptor_chains=(),
            expected_entities=grouped_info[gk]["expected_entities"],
            declared_chemistry=default_chem,
            stage="refolding" if inf_doc is not None else "",
            independence_unproven=grouped_info[gk]["independence_unproven"],
            is_summary_alias_group=grouped_info[gk]["is_summary_alias"],
            alias_prefix=grouped_info[gk]["alias_prefix"],
        )
        for gk in grouped_order
    )

    schema_validation = {
        "valid": (False if inf_errors else None),
        "checked": bool(inf_errors),
        "checked_count": (1 if inf_errors else 0),
        "schema_id": (inf_doc.get("schema") if isinstance(inf_doc, dict) else None),
        "schema_sha256": None,
        "validator": "structure_inference_adapter",
        "errors": inf_errors,
    }
    return AdapterOutput(
        input_mode="structure_inference",
        groups=groups,
        schema_validation=schema_validation,
        layer2_model_actual_read={
            "input_mode": "structure_inference",
            "inference_manifest_present": inf_doc is not None,
            "inference_schema": (inf_doc.get("schema") if isinstance(inf_doc, dict) else None),
            "request_present": request_doc is not None,
            "request_entry_count": len({id(v) for v in req_entities_by_entry.values()}),
            "observation_group_count": sum(1 for g in groups if not g.is_summary_alias_group),
            "summary_alias_count": sum(1 for g in groups if g.is_summary_alias_group),
        },
        cohort_output_name=None,
        cohort_sha256=None,
        request_present=request_doc is not None,
        candidate_count=None,
    )


# ---------------------------------------------------------------------------
# Stage B — Single Unified EntityBundle Core (ZERO tool/modality/doc branching)
# ---------------------------------------------------------------------------


def _rep_sort_key(rep: RepresentationItem) -> tuple[int, str]:
    fmt = (rep.declared_format or _format_from_name(rep.output_name) or "").lower()
    prio = 0 if fmt in ("mmcif", "cif") else (1 if fmt == "pdb" else 2)
    return (prio, rep.output_name)


def _match_expected_instance(
    bundle: gbe.EntityBundle,
    decl: ExpectedEntityDecl,
    used_keys: set[str],
) -> gbe.MolecularInstance | None:
    pool = [
        inst for inst in bundle.instances
        if inst.entity_kind == decl.entity_kind and inst.instance_key not in used_keys
    ]
    if not pool:
        return None
    if decl.chain_ids:
        by_auth = [inst for inst in pool if inst.auth_asym_id in decl.chain_ids]
        if by_auth:
            if decl.entity_kind == "ligand" and decl.ccd_codes:
                exact_ccd = [inst for inst in by_auth if inst.comp_id.upper() in decl.ccd_codes]
                if exact_ccd:
                    return exact_ccd[0]
            return by_auth[0]
        by_label = [inst for inst in pool if inst.label_asym_id in decl.chain_ids]
        if by_label:
            return by_label[0]
        return None
    # Unnamed expected entity: match by polymer_type or CCD code, then deterministic order
    if decl.entity_kind == "polymer" and decl.polymer_type:
        by_pt = [inst for inst in pool if inst.polymer_type == decl.polymer_type]
        if by_pt:
            if decl.sequence:
                exact_seq = [inst for inst in by_pt if inst.sequence.upper() == decl.sequence]
                if exact_seq:
                    return exact_seq[0]
            return by_pt[0]
    if decl.entity_kind == "ligand" and decl.ccd_codes:
        exact_ccd = [inst for inst in pool if inst.comp_id.upper() in decl.ccd_codes]
        if exact_ccd:
            return exact_ccd[0]
    return pool[0]


def _resolve_reference_instance(
    reference_structure_path: str | Path | None,
    *,
    chain_id: str,
) -> gbe.MolecularInstance | None:
    if not reference_structure_path:
        return None
    p = Path(reference_structure_path)
    if not p.is_file():
        return None
    rb = gbe.parse_structure(p)
    polys = [i for i in rb.polymers() if i.auth_asym_id == chain_id]
    if polys:
        return polys[0]
    all_p = rb.polymers()
    return all_p[0] if len(all_p) == 1 else None


def _evaluate_representation(
    rep: RepresentationItem,
    group: ObservationGroup,
    *,
    topo_cfg: Mapping[str, Any],
    reference_structure_path: str | Path | None,
    plural_mode: bool = False,
) -> dict[str, Any]:
    """Evaluate ONE staged coordinate representation strictly through EntityBundle."""
    import hashlib

    reasons: list[str] = []
    unassessed_reasons: list[str] = []
    status = "ELIGIBLE"
    member_entity_sha = ""
    member_entity_ver = gbe.ENTITY_DIGEST_VERSION
    closure_rep: dict[str, Any] | None = None
    chirality_rep: dict[str, Any] | None = None
    iface_rep: dict[str, Any] | None = None
    rec_cons_rep: dict[str, Any] | None = None
    geom_rep: dict[str, Any] | None = None
    steric_clash_rep: dict[str, Any] | None = None
    per_chain_verification: dict[str, Any] | None = None
    sidechain_clash_backbone_only = False
    entity_checks: list[dict[str, Any]] = []
    observed_ligand_comps: list[str] = []
    observed_polymer_seqs: dict[str, str] = {}
    bundle_meta: dict[str, Any] = {}

    eff_sha = rep.staged_sha256 or rep.declared_sha256
    if rep.path is None or not rep.path.is_file():
        status = "INELIGIBLE_CONTRADICTED"
        reasons.append(f"missing_staged_structure:{rep.output_name}")
    elif rep.declared_sha256 and rep.staged_sha256 and rep.declared_sha256 != rep.staged_sha256:
        status = "INELIGIBLE_CONTRADICTED"
        reasons.append(
            f"structure_sha256_mismatch:declared={rep.declared_sha256[:12]},staged={rep.staged_sha256[:12]}"
        )
    else:
        bundle = gbe.parse_structure(rep.path)
        if bundle.non_finite_atom_count > 0:
            status = "INELIGIBLE_CONTRADICTED"
            reasons.append(f"non_finite_atoms:{bundle.non_finite_atom_count}")
        if len(bundle.instances) == 0:
            status = "INELIGIBLE_CONTRADICTED"
            reasons.append("empty_coordinate_structure")

        observed_ligand_comps = sorted(inst.comp_id.upper() for inst in bundle.ligands() if inst.comp_id)
        observed_polymer_seqs = sorted(
            [inst.auth_asym_id, str(inst.polymer_type or ""), inst.sequence]
            for inst in bundle.polymers()
        )
        geom_rep = gbe.compute_all_atom_geometry(
            bundle,
            clash_cutoff_angstrom=topo_cfg["clash_cutoff_angstrom"],
            contact_cutoff_angstrom=topo_cfg["contact_cutoff_angstrom"],
        )
        bundle_meta = {
            "format": bundle.format,
            "model_selection": {
                "model": bundle.selected_model_name,
                "source": bundle.model_selection_source,
                "model_count": bundle.model_count,
            },
            "instance_count": len(bundle.instances),
            "water_count": bundle.water_count,
            "non_finite_atoms": bundle.non_finite_atom_count,
        }

        if group.declared_chemical_confirmed is False:
            status = "INELIGIBLE_CONTRADICTED"
            reasons.append("chemical_identity_unconfirmed_or_contradicted")
        if group.producer_member_verdict in ("FAIL", "CONTRADICTED", "REJECTED"):
            status = "INELIGIBLE_CONTRADICTED"
            reasons.append(f"member_verdict:{group.producer_member_verdict}")
        if group.declaration_contradictions:
            status = "INELIGIBLE_CONTRADICTED"
            reasons.extend(group.declaration_contradictions)

        # 1) Role-agnostic expected-entity stoichiometry & identity reconciliation
        if plural_mode and group.missing_declared_sequences:
            for tag in group.missing_declared_sequences:
                unassessed_reasons.append(f"missing_declared_sequence:{tag}")
                entity_checks.append({
                    "declared_chain_ids": [tag.split(":", 1)[-1]],
                    "entity_kind": "polymer",
                    "observed_chain_id": None,
                    "observed_comp_id": None,
                    "status": "unverified",
                    "detail": f"missing_declared_sequence:{tag}",
                })
        used_keys: set[str] = set()
        for decl in group.expected_entities:
            inst = _match_expected_instance(bundle, decl, used_keys)
            if inst is not None:
                used_keys.add(inst.instance_key)
            if plural_mode and decl.entity_kind == "polymer" and not (decl.sequence or "").strip():
                tag = ",".join(decl.chain_ids) or decl.entity_kind
                unassessed_reasons.append(f"missing_declared_sequence:{tag}")
                entity_checks.append({
                    "declared_chain_ids": list(decl.chain_ids),
                    "entity_kind": decl.entity_kind,
                    "observed_chain_id": inst.auth_asym_id if inst is not None else None,
                    "observed_comp_id": None,
                    "status": "unverified",
                    "detail": "missing_declared_sequence",
                })
                continue
            rec = gbe.reconcile_entity_identity(
                inst,
                declared_kind=decl.entity_kind,
                declared_polymer_type=decl.polymer_type,
                declared_sequence=decl.sequence,
                declared_ccd_codes=decl.ccd_codes,
                declared_smiles=decl.smiles,
            )
            entity_checks.append({
                "declared_chain_ids": list(decl.chain_ids),
                "entity_kind": decl.entity_kind,
                "observed_chain_id": inst.auth_asym_id if inst is not None else None,
                "observed_comp_id": (inst.comp_id if inst is not None and inst.entity_kind == "ligand" else None),
                "status": rec["status"],
                "detail": rec["detail"],
            })
            if rec["status"] == "contradicted":
                status = "INELIGIBLE_CONTRADICTED"
                tag = ",".join(decl.chain_ids) or decl.entity_kind
                reasons.append(f"entity_{tag}:{rec['detail']}")
            elif rec["status"] == "unverified":
                tag = ",".join(decl.chain_ids) or decl.entity_kind
                unassessed_reasons.append(f"entity_{tag}:{rec['detail']}")

        # 2) Declared-role checks — executed ONLY when roles were explicitly declared!
        roles_declared = bool(group.declared_binder_chains)
        if plural_mode and not roles_declared:
            # Plural verifier (/4) requires affirmative binder_chains coverage — NEVER pass as NOT_APPLICABLE + ELIGIBLE!
            unassessed_reasons.append("missing_declared_binder_chains")
        if roles_declared and plural_mode:
            continuity_by_chain: dict[str, Any] = {}
            chirality_by_chain: dict[str, Any] = {}
            per_chain_digests: list[tuple[str, str]] = []
            total_chiral_inv = 0
            total_proxy_sub = 0
            all_chiral_verdicts: list[str] = []

            for bcid in group.declared_binder_chains:
                binder_insts = [i for i in bundle.polymers() if i.auth_asym_id == bcid]
                binder_inst = binder_insts[0] if binder_insts else None
                if binder_inst is None:
                    status = "INELIGIBLE_CONTRADICTED"
                    reasons.append(f"missing_binder_chain:{bcid}")
                    continuity_by_chain[bcid] = {"chain_id": bcid, "verdict": "FAIL", "reason": "missing_binder_chain"}
                    chirality_by_chain[bcid] = {"verdict": "FAIL", "reason": "missing_binder_chain"}
                    continue

                if group.declared_chemistry != "linear":
                    closure_rep = gbe.check_closure(
                        bundle,
                        binder_inst,
                        chemistry=group.declared_chemistry,
                        link_spec=topo_cfg["link_spec"],
                        bond_range_angstrom=topo_cfg["bond_range_angstrom"],
                        amide_angle_range_deg=topo_cfg["amide_angle_range_deg"],
                        require_struct_conn=topo_cfg["require_struct_conn"],
                        expected_construct_length=topo_cfg["expected_construct_length"],
                    )
                    if closure_rep["verdict"] == "FAIL":
                        status = "INELIGIBLE_CONTRADICTED"
                        reasons.append(f"closure_fail:{bcid}:{closure_rep.get('reason')}")
                    elif closure_rep["verdict"] == "UNASSESSED":
                        unassessed_reasons.append(f"closure_unassessed:{bcid}:{closure_rep.get('reason')}")

                if binder_inst.polymer_type == "protein":
                    cont_rep = gbe.check_backbone_continuity(binder_inst, max_peptide_bond_angstrom=2.0)
                    continuity_by_chain[bcid] = cont_rep
                    if cont_rep["verdict"] != "PASS":
                        status = "INELIGIBLE_CONTRADICTED"
                        reasons.append(
                            f"backbone_continuity_fail:{bcid}:breaks={cont_rep['peptide_break_count']},"
                            f"missing={cont_rep['missing_backbone_count']}"
                        )

                    ref_binder = _resolve_reference_instance(reference_structure_path, chain_id=bcid)
                    c_rep = gbe.check_chirality(
                        bundle,
                        binder_inst,
                        reference_instance=ref_binder,
                        declared_comp_ids=list(group.declared_comp_ids) if (group.declared_comp_ids and len(group.declared_binder_chains) == 1) else None,
                        min_abs_volume=topo_cfg["min_abs_volume"],
                    )
                    chirality_by_chain[bcid] = c_rep
                    all_chiral_verdicts.append(str(c_rep.get("verdict") or "UNASSESSED"))
                    total_chiral_inv += int(c_rep.get("inverted_centers") or 0)
                    total_proxy_sub += int(c_rep.get("proxy_residue_substitution_count") or 0)
                    if c_rep["verdict"] == "FAIL":
                        status = "INELIGIBLE_CONTRADICTED"
                        if c_rep.get("inverted_centers"):
                            reasons.append(f"chiral_inversions:{bcid}:{c_rep['inverted_centers']}")
                        if c_rep.get("proxy_residue_substitution_count"):
                            reasons.append(f"d_aa_proxy_substitutions:{bcid}:{c_rep['proxy_residue_substitution_count']}")
                    elif c_rep["verdict"] == "UNASSESSED":
                        unassessed_res = c_rep.get("unassessed_residues") or ()
                        only_unk_backbone = (
                            group.eval_role == "generation"
                            and int(c_rep.get("near_planar_centers") or 0) == 0
                            and int(c_rep.get("missing_atom_centers") or 0) > 0
                            and bool(unassessed_res)
                            and all(
                                str(u.get("comp_id") or "").upper() == "UNK"
                                and str(u.get("reason") or "") == "missing_chiral_atoms"
                                for u in unassessed_res
                            )
                        )
                        if only_unk_backbone:
                            sidechain_clash_backbone_only = True
                            reasons.append(f"backbone_only_unk_residues:{bcid}:{c_rep['missing_atom_centers']}")
                        else:
                            unassessed_reasons.append(
                                f"chirality_unassessed:{bcid}:missing={c_rep.get('missing_atom_centers')},"
                                f"near_planar={c_rep.get('near_planar_centers')}"
                            )

                c_sha, c_ver = gbe.compute_member_entity_digest(
                    binder_inst,
                    chemistry=group.declared_chemistry,
                    covalent_links=(
                        [closure_rep["endpoints"]]
                        if isinstance(closure_rep, Mapping) and isinstance(closure_rep.get("endpoints"), Mapping)
                        else ()
                    ),
                )
                per_chain_digests.append((bcid, c_sha))

            if all_chiral_verdicts:
                if "FAIL" in all_chiral_verdicts:
                    agg_chiral_verdict = "FAIL"
                elif "UNASSESSED" in all_chiral_verdicts:
                    agg_chiral_verdict = "UNASSESSED"
                else:
                    agg_chiral_verdict = "PASS"
                chirality_rep = {
                    "verdict": agg_chiral_verdict,
                    "inverted_centers": total_chiral_inv,
                    "proxy_residue_substitution_count": total_proxy_sub,
                    "by_chain": chirality_by_chain,
                }

            if len(per_chain_digests) == len(group.declared_binder_chains) and per_chain_digests:
                if len(per_chain_digests) == 1:
                    member_entity_sha = per_chain_digests[0][1]
                    member_entity_ver = gbe.ENTITY_DIGEST_VERSION
                else:
                    composite_src = "|".join(f"{cid}:{dig}" for cid, dig in per_chain_digests)
                    member_entity_sha = hashlib.sha256(composite_src.encode("utf-8")).hexdigest()
                    member_entity_ver = MULTICHAIN_ENTITY_DIGEST_VERSION

            if group.declared_receptor_chains:
                sel = gbe.select_bound_entities(
                    bundle,
                    binder_chains=list(group.declared_binder_chains),
                    target_chains=list(group.declared_receptor_chains),
                )
                if sel.unresolved_reasons:
                    status = "INELIGIBLE_CONTRADICTED"
                    reasons.extend(sel.unresolved_reasons)
                rec_cons_rep = gbe.check_receptor_conservation(sel)
                for ent in sel.receptors():
                    if ent.identity_status == "contradicted":
                        status = "INELIGIBLE_CONTRADICTED"
                        reasons.append(f"receptor_{ent.output_chain_id}:{ent.identity_detail}")
                iface_rep = gbe.compute_interface_metrics(
                    sel,
                    clash_cutoff_angstrom=topo_cfg["clash_cutoff_angstrom"],
                    contact_cutoff_angstrom=topo_cfg["contact_cutoff_angstrom"],
                )

            declared_all_chains = set(group.declared_binder_chains) | set(group.declared_receptor_chains)
            undeclared_partner_chains = sorted({
                inst.auth_asym_id
                for inst in bundle.polymers()
                if inst.auth_asym_id and inst.auth_asym_id not in declared_all_chains
            })
            if undeclared_partner_chains:
                unassessed_reasons.append(
                    f"undeclared_complex_polymer_chains:{','.join(undeclared_partner_chains)}"
                )
            eff_receptor_chains = tuple(dict.fromkeys([*group.declared_receptor_chains, *undeclared_partner_chains]))

            steric_clash_rep = gbe.compute_steric_clashes(
                rep.path,
                binder_chains=group.declared_binder_chains,
                receptor_chains=eff_receptor_chains,
                clash_cutoff_angstrom=topo_cfg["clash_cutoff_angstrom"],
                model_name=bundle.selected_model_name,
                connections=bundle.connections,
            )
            if steric_clash_rep["total_backbone_clashes"] > 0:
                status = "INELIGIBLE_CONTRADICTED"
                reasons.append(f"severe_backbone_clash:{steric_clash_rep['total_backbone_clashes']}")
            elif steric_clash_rep["total_sidechain_only_clashes"] > 0:
                if group.eval_role == "generation":
                    sidechain_clash_backbone_only = True
                    reasons.append(f"severe_sidechain_clash:{steric_clash_rep['total_sidechain_only_clashes']}")
                else:
                    status = "INELIGIBLE_CONTRADICTED"
                    reasons.append(f"severe_sidechain_clash:{steric_clash_rep['total_sidechain_only_clashes']}")

            per_chain_verification = {
                "binder_chains": list(group.declared_binder_chains),
                "receptor_chains": list(group.declared_receptor_chains),
                "binder_chains_verified": [c for c in group.declared_binder_chains if c in continuity_by_chain and continuity_by_chain[c].get("verdict") == "PASS"],
                "continuity_by_chain": continuity_by_chain,
                "chirality_by_chain": {k: v.get("verdict") for k, v in chirality_by_chain.items()},
                "per_chain_entity_digests": {cid: dig for cid, dig in per_chain_digests},
                "steric_clashes": steric_clash_rep,
            }
        elif roles_declared:
            binder_cid = group.declared_binder_chains[0]
            binder_insts = [i for i in bundle.polymers() if i.auth_asym_id == binder_cid]
            binder_inst = binder_insts[0] if binder_insts else None
            if binder_inst is None:
                status = "INELIGIBLE_CONTRADICTED"
                reasons.append(f"missing_binder_chain:{binder_cid}")
            else:
                if group.declared_chemistry != "linear":
                    closure_rep = gbe.check_closure(
                        bundle,
                        binder_inst,
                        chemistry=group.declared_chemistry,
                        link_spec=topo_cfg["link_spec"],
                        bond_range_angstrom=topo_cfg["bond_range_angstrom"],
                        amide_angle_range_deg=topo_cfg["amide_angle_range_deg"],
                        require_struct_conn=topo_cfg["require_struct_conn"],
                        expected_construct_length=topo_cfg["expected_construct_length"],
                    )
                    if closure_rep["verdict"] == "FAIL":
                        status = "INELIGIBLE_CONTRADICTED"
                        reasons.append(f"closure_fail:{closure_rep.get('reason')}")
                    elif closure_rep["verdict"] == "UNASSESSED":
                        unassessed_reasons.append(f"closure_unassessed:{closure_rep.get('reason')}")

                if binder_inst.polymer_type == "protein":
                    ref_binder = _resolve_reference_instance(reference_structure_path, chain_id=binder_cid)
                    chirality_rep = gbe.check_chirality(
                        bundle,
                        binder_inst,
                        reference_instance=ref_binder,
                        declared_comp_ids=list(group.declared_comp_ids) if group.declared_comp_ids else None,
                        min_abs_volume=topo_cfg["min_abs_volume"],
                    )
                    if chirality_rep["verdict"] == "FAIL":
                        status = "INELIGIBLE_CONTRADICTED"
                        if chirality_rep.get("inverted_centers"):
                            reasons.append(f"chiral_inversions:{chirality_rep['inverted_centers']}")
                        if chirality_rep.get("proxy_residue_substitution_count"):
                            reasons.append(
                                f"d_aa_proxy_substitutions:{chirality_rep['proxy_residue_substitution_count']}"
                            )
                    elif chirality_rep["verdict"] == "UNASSESSED":
                        unassessed_reasons.append(
                            f"chirality_unassessed:missing={chirality_rep.get('missing_atom_centers')},"
                            f"near_planar={chirality_rep.get('near_planar_centers')}"
                        )

                member_entity_sha, member_entity_ver = gbe.compute_member_entity_digest(
                    binder_inst,
                    chemistry=group.declared_chemistry,
                    covalent_links=(
                        [closure_rep["endpoints"]]
                        if isinstance(closure_rep, Mapping) and isinstance(closure_rep.get("endpoints"), Mapping)
                        else ()
                    ),
                )

            if group.declared_receptor_chains:
                sel = gbe.select_bound_entities(
                    bundle,
                    binder_chains=list(group.declared_binder_chains),
                    target_chains=list(group.declared_receptor_chains),
                )
                if sel.unresolved_reasons:
                    status = "INELIGIBLE_CONTRADICTED"
                    reasons.extend(sel.unresolved_reasons)
                rec_cons_rep = gbe.check_receptor_conservation(sel)
                for ent in sel.receptors():
                    if ent.identity_status == "contradicted":
                        status = "INELIGIBLE_CONTRADICTED"
                        reasons.append(f"receptor_{ent.output_chain_id}:{ent.identity_detail}")
                iface_rep = gbe.compute_interface_metrics(
                    sel,
                    clash_cutoff_angstrom=topo_cfg["clash_cutoff_angstrom"],
                    contact_cutoff_angstrom=topo_cfg["contact_cutoff_angstrom"],
                )

        if status == "ELIGIBLE" and unassessed_reasons:
            status = "INELIGIBLE_UNASSESSED"
            reasons.extend(unassessed_reasons)

    file_rec: dict[str, Any] = {
        "group_key": group.group_key,
        "member_id": group.member_id,
        "evaluation_id": group.evaluation_id,
        "output_name": rep.output_name,
        "sha256": eff_sha,
        "structure_sha256": eff_sha,
        "member_entity_sha256": member_entity_sha or None,
        "member_entity_digest_version": member_entity_ver if member_entity_sha else None,
        "role_checks_status": ("ASSESSED" if group.declared_binder_chains else "NOT_APPLICABLE"),
        **({"binder_chain": group.declared_binder_chains[0]} if len(group.declared_binder_chains) == 1
           else ({"binder_chain": list(group.declared_binder_chains)} if group.declared_binder_chains else {})),
        **({"receptor_chains": list(group.declared_receptor_chains)} if group.declared_receptor_chains else {}),
        **bundle_meta,
        "observed_ligand_comp_ids": observed_ligand_comps,
        "observed_polymer_sequences": observed_polymer_seqs,
        **({"all_atom_geometry": geom_rep} if geom_rep is not None else {}),
        **({"entity_reconciliation": entity_checks} if entity_checks else {}),
        **({"closure": closure_rep} if closure_rep is not None else {}),
        **({"chirality": chirality_rep} if chirality_rep is not None else {}),
        **({"interface": iface_rep} if iface_rep is not None else {}),
        **({"receptor_conservation": rec_cons_rep} if rec_cons_rep is not None else {}),
        **({"steric_clashes": steric_clash_rep} if steric_clash_rep is not None else {}),
        **({"per_chain_verification": per_chain_verification} if per_chain_verification is not None else {}),
        **({"sidechain_clash_backbone_only": True} if sidechain_clash_backbone_only else {}),
        "is_summary_alias": rep.is_summary_alias,
        "status": status,
        "reasons": list(reasons),
    }
    return file_rec


def verify_observation_groups(
    groups: Sequence[ObservationGroup],
    *,
    topo_cfg: Mapping[str, Any],
    criteria_sha256: str,
    schema_errors: Sequence[str],
    reference_structure_path: str | Path | None = None,
    plural_mode: bool = False,
) -> dict[str, Any]:
    """Single unified verification core operating strictly over normalized ObservationGroups."""
    recomputed_files: dict[str, dict[str, Any]] = {}
    per_observation: dict[str, dict[str, Any]] = {}
    eligibility_rows: list[dict[str, Any]] = []
    representation_discrepancies: list[dict[str, Any]] = []
    sha_to_non_alias_groups: dict[str, list[tuple[str, str]]] = {}
    non_alias_shas_by_prefix: dict[str, set[str]] = {}
    independence_unproven_groups: list[str] = []

    any_contradicted = False
    any_eligible = False
    any_unassessed = False

    total_chiral_inversions = 0
    total_proxy_subs = 0
    total_receptor_mutations = 0
    total_severe_clashes: int | None = None
    global_min_dist: float | None = None
    observed_unit_count = 0
    artifact_count = 0
    any_roles_declared = False

    # First pass: evaluate all non-alias groups so summary aliases can verify consistency against them.
    ordered_groups = [
        *[g for g in groups if not g.is_summary_alias_group],
        *[g for g in groups if g.is_summary_alias_group],
    ]

    for group in ordered_groups:
        if group.declared_binder_chains:
            any_roles_declared = True
        if group.independence_unproven:
            independence_unproven_groups.append(group.group_key)

        sorted_reps = sorted(group.representations, key=_rep_sort_key)
        rep_results: list[tuple[RepresentationItem, dict[str, Any]]] = []
        for rep in sorted_reps:
            res = _evaluate_representation(
                rep,
                group,
                topo_cfg=topo_cfg,
                reference_structure_path=reference_structure_path,
                plural_mode=plural_mode,
            )
            recomputed_files[rep.output_name] = res
            rep_results.append((rep, res))
            artifact_count += 1

        if not rep_results:
            continue

        primary_rep, primary_res = rep_results[0]

        # Compare multi-representation siblings within the SAME producer-declared group_key
        if len(rep_results) > 1:
            for field_name, extractor in (
                ("ligand_comp_ids", lambda r: r.get("observed_ligand_comp_ids", [])),
                ("polymer_sequences", lambda r: r.get("observed_polymer_sequences", [])),
                ("total_heavy_atoms", lambda r: (r.get("all_atom_geometry") or {}).get("total_heavy_atoms")),
                ("severe_clash_count", lambda r: (r.get("all_atom_geometry") or {}).get("severe_clash_count")),
                ("member_entity_sha256", lambda r: r.get("member_entity_sha256")),
            ):
                vals = {rep.output_name: extractor(res) for rep, res in rep_results}
                distinct = {json.dumps(v, sort_keys=True) for v in vals.values()}
                if len(distinct) > 1:
                    representation_discrepancies.append({
                        "group_key": group.group_key,
                        "field": field_name,
                        "values_by_output": vals,
                    })
            dist_vals = {
                rep.output_name: (res.get("all_atom_geometry") or {}).get("min_heavy_atom_dist_A")
                for rep, res in rep_results
            }
            numeric_dists = [float(v) for v in dist_vals.values() if isinstance(v, (int, float))]
            has_none_mix = len(numeric_dists) != len(dist_vals) and len(numeric_dists) > 0
            if has_none_mix or (len(numeric_dists) >= 2 and (max(numeric_dists) - min(numeric_dists)) > 0.01):
                representation_discrepancies.append({
                    "group_key": group.group_key,
                    "field": "min_heavy_atom_dist_A",
                    "values_by_output": dist_vals,
                })

        # Track non-alias observations vs top_summary_copy aliases
        if group.is_summary_alias_group:
            alias_sha = primary_res.get("structure_sha256") or ""
            peer_shas = non_alias_shas_by_prefix.get(group.alias_prefix or "", set())
            if peer_shas and alias_sha and alias_sha not in peer_shas:
                representation_discrepancies.append({
                    "group_key": group.group_key,
                    "field": "summary_alias_sha256_mismatch",
                    "values_by_output": {primary_rep.output_name: alias_sha},
                    "peer_sample_sha256s": sorted(peer_shas),
                })
        else:
            observed_unit_count += 1
            for rep, res in rep_results:
                sha = str(res.get("structure_sha256") or "")
                if sha:
                    sha_to_non_alias_groups.setdefault(sha, []).append((group.group_key, rep.output_name))
                    if group.alias_prefix:
                        non_alias_shas_by_prefix.setdefault(group.alias_prefix, set()).add(sha)

            # Aggregate observation-level counts ONCE per ObservationGroup (from canonical primary rep!)
            geom = primary_res.get("all_atom_geometry") or {}
            iface = primary_res.get("interface") or {}
            obs_clashes = (
                iface["cross_interface_severe_clashes"]
                if iface.get("cross_interface_severe_clashes") is not None
                else geom.get("severe_clash_count")
            )
            obs_min_dist = (
                iface["min_heavy_atom_dist_A"]
                if iface.get("min_heavy_atom_dist_A") is not None
                else geom.get("min_heavy_atom_dist_A")
            )
            if obs_clashes is not None:
                total_severe_clashes = (total_severe_clashes or 0) + int(obs_clashes)
            if obs_min_dist is not None:
                global_min_dist = float(obs_min_dist) if global_min_dist is None else min(global_min_dist, float(obs_min_dist))

            ch = primary_res.get("chirality") or {}
            total_chiral_inversions += int(ch.get("inverted_centers") or 0)
            total_proxy_subs += int(ch.get("proxy_residue_substitution_count") or 0)
            rc = primary_res.get("receptor_conservation") or {}
            total_receptor_mutations += int(rc.get("total_receptor_mutations") or 0)

            obs_summary: dict[str, Any] = {
                "group_key": group.group_key,
                "member_id": group.member_id,
                "evaluation_id": group.evaluation_id,
                "primary_output": primary_rep.output_name,
                "representations": [rep.output_name for rep, _ in rep_results],
                "representation_count": len(rep_results),
                "role_checks_status": primary_res["role_checks_status"],
                **({"binder_chain": primary_res["binder_chain"]} if "binder_chain" in primary_res else {}),
                **({"receptor_chains": primary_res["receptor_chains"]} if "receptor_chains" in primary_res else {}),
                "min_heavy_atom_dist_A": obs_min_dist,
                "severe_clash_count": obs_clashes,
                "independence_unproven": group.independence_unproven,
                "status": primary_res["status"],
                "reasons": list(primary_res["reasons"]),
            }
            per_observation[group.group_key] = obs_summary

        # Emit one consumption_eligibility row per staged coordinate artifact
        for rep, res in rep_results:
            eff_sha = str(res.get("structure_sha256") or "")
            final_status = str(res["status"])
            final_reasons = list(res["reasons"])
            if schema_errors:
                final_status = "INELIGIBLE_UNASSESSED"
                final_reasons = [*final_reasons, *[f"schema:{e}" for e in schema_errors]]

            is_pre_closure_backbone = (
                group.stage == "generation"
                and not schema_errors
                and final_status == "INELIGIBLE_CONTRADICTED"
                and bool(final_reasons)
                and all(r.startswith("closure_fail:") for r in final_reasons)
            )
            is_generation_sidechain_backbone_only = (
                plural_mode
                and not schema_errors
                and final_status == "ELIGIBLE"
                and bool(res.get("sidechain_clash_backbone_only"))
                and group.eval_role == "generation"
            )
            if is_generation_sidechain_backbone_only:
                row_status = "BACKBONE_ONLY_ELIGIBLE"
                row_reason_str = "eligible_for_backbone_downstream_only:" + "; ".join(final_reasons)
                backbone_status = "ELIGIBLE"
                any_eligible = True
            elif is_pre_closure_backbone:
                row_status = "BACKBONE_ONLY_ELIGIBLE"
                row_reason_str = "eligible_for_backbone_downstream_pre_closure"
                backbone_status = "ELIGIBLE"
                any_eligible = True
            elif final_status == "INELIGIBLE_CONTRADICTED":
                row_status = "INELIGIBLE_CONTRADICTED"
                row_reason_str = "; ".join(final_reasons) if final_reasons else "contradicted_by_bio_verifier"
                backbone_status = "INELIGIBLE_CONTRADICTED"
                any_contradicted = True
            elif final_status == "ELIGIBLE":
                row_status = "ELIGIBLE"
                row_reason_str = "verified_by_bio_verifier"
                backbone_status = "ELIGIBLE"
                any_eligible = True
            else:
                row_status = "INELIGIBLE_UNASSESSED"
                row_reason_str = "; ".join(final_reasons) if final_reasons else "unassessed_by_bio_verifier"
                backbone_status = "INELIGIBLE_UNASSESSED"
                any_unassessed = True

            verified_dims = ["coordinates", "entities"] if row_status in ("ELIGIBLE", "BACKBONE_ONLY_ELIGIBLE") else []
            if not schema_errors and group.stage and row_status in ("ELIGIBLE", "BACKBONE_ONLY_ELIGIBLE"):
                verified_dims.insert(0, "schema")
            closure_rep = res.get("closure")
            chirality_rep = res.get("chirality")
            if row_status == "ELIGIBLE" and isinstance(closure_rep, Mapping) and closure_rep.get("verdict") == "PASS":
                verified_dims.append("covalent_closure")
                if int(closure_rep.get("matching_original_struct_conn_count") or 0) > 0:
                    verified_dims.append("original_covalent_connectivity")
            if (
                row_status in ("ELIGIBLE", "BACKBONE_ONLY_ELIGIBLE")
                and isinstance(chirality_rep, Mapping)
                and chirality_rep.get("verdict") == "PASS"
            ):
                verified_dims.append("stereochemistry")
            if plural_mode and row_status in ("ELIGIBLE", "BACKBONE_ONLY_ELIGIBLE") and res.get("per_chain_verification"):
                verified_dims.append("backbone_continuity")
                verified_dims.append("plural_chain_identity")
            missing_dims = list(final_reasons) if row_status == "INELIGIBLE_UNASSESSED" else []

            row_doc: dict[str, Any] = {
                "member_id": group.member_id,
                "evaluation_id": group.evaluation_id,
                "output_name": rep.output_name,
                "sha256": eff_sha,
                "output_sha256": eff_sha,
                "structure_sha256": eff_sha,
                "criteria_sha256": str(criteria_sha256 or ""),
                "downstream_purpose": "general_downstream",
                "eligibility_status": row_status,
                "status": row_status,
                "reason": row_reason_str,
                "reasons": list(final_reasons),
                "verified_dimensions": verified_dims,
                "missing_dimensions": missing_dims,
            }
            if res.get("member_entity_sha256"):
                row_doc["member_entity_sha256"] = res["member_entity_sha256"]
                row_doc["member_entity_digest_version"] = res["member_entity_digest_version"]
            eligibility_rows.append(row_doc)
            if plural_mode:
                bb_doc = dict(row_doc)
                bb_doc["downstream_purpose"] = "backbone_downstream"
                bb_doc["eligibility_status"] = backbone_status
                bb_doc["status"] = backbone_status
                bb_doc["missing_dimensions"] = list(final_reasons) if backbone_status == "INELIGIBLE_UNASSESSED" else []
                eligibility_rows.append(bb_doc)

    # Detect distinct declared identities whose staged files share identical bytes
    identical_byte_collisions: list[dict[str, Any]] = []
    for sha, entries in sorted(sha_to_non_alias_groups.items()):
        distinct_gks = sorted({gk for gk, _ in entries})
        if len(distinct_gks) >= 2:
            identical_byte_collisions.append({
                "sha256": sha,
                "group_keys": distinct_gks,
                "output_names": sorted({nm for _, nm in entries}),
            })

    observations_summary: dict[str, Any] = {
        "observed_unit_count": observed_unit_count,
        "artifact_count": artifact_count,
        "roles_declared": any_roles_declared,
        "min_heavy_atom_dist_A": round(global_min_dist, 4) if global_min_dist is not None else None,
        "severe_clash_count": total_severe_clashes,
        "representation_discrepancy_count": len(representation_discrepancies),
        "representation_discrepancies": representation_discrepancies,
        "identical_byte_collision_count": len(identical_byte_collisions),
        "identical_byte_collisions": identical_byte_collisions,
        "independence_unproven": bool(independence_unproven_groups),
        "independence_unproven_count": len(independence_unproven_groups),
        "independence_unproven_groups": sorted(independence_unproven_groups),
    }

    return {
        "any_contradicted": any_contradicted,
        "any_eligible": any_eligible,
        "any_unassessed": any_unassessed,
        "observations_summary": observations_summary,
        "layer3": {
            "observed_unit_count": observed_unit_count,
            "files_verified": len(recomputed_files),
            "total_chiral_inversions": total_chiral_inversions,
            "total_proxy_substitutions": total_proxy_subs,
            "total_receptor_mutations": total_receptor_mutations,
            "total_cross_interface_severe_clashes": total_severe_clashes if total_severe_clashes is not None else 0,
            "min_heavy_atom_dist_A": observations_summary["min_heavy_atom_dist_A"],
            "representation_discrepancies": representation_discrepancies,
            "identical_byte_collisions": identical_byte_collisions,
            "independence_unproven_groups": sorted(independence_unproven_groups),
            "per_observation": per_observation,
            "per_file": recomputed_files,
        },
        "consumption_eligibility": eligibility_rows,
    }


# ---------------------------------------------------------------------------
# Stage C — Top-Level v3 Entrypoint
# ---------------------------------------------------------------------------


def verify_staged_job_v3(
    *,
    job_id: str,
    run_id: str,
    capability: str,
    staged_files: Mapping[str, tuple[Path, str]],
    target_spec: Mapping[str, Any] | None = None,
    evaluation_criteria: Mapping[str, Any] | None = None,
    criteria_sha256: str = "",
    reference_structure_path: str | Path | None = None,
    request_doc: Any = None,
    contract_schemas: Mapping[str, Any] | None = None,
    pkg_digest_helper: Mapping[str, Any] | None = None,
    verifier_id: str | None = None,
    operator_version: str | None = None,
) -> dict[str, Any]:
    from .verify_cli import _compute_library_digest

    eff_verifier_id = verifier_id or VERIFIER_ID_V3
    eff_operator_version = operator_version or OPERATOR_VERSION_V3
    lib_sha, digest_spec = _compute_library_digest(pkg_digest_helper)
    published = [
        {"output_name": name, "sha256": str(sha)}
        for name, (_, sha) in sorted(staged_files.items())
    ]

    # Stage A dispatch strictly by staged artifact structure (candidate-cohort.json vs native structures)
    cohort_name, cohort_path, cohort_sha = _find_staged(staged_files, "candidate-cohort.json")
    if cohort_path is not None and cohort_path.is_file() and cohort_name is not None:
        adapted = _adapt_candidate_cohort(
            cohort_name=cohort_name,
            cohort_path=cohort_path,
            cohort_sha=str(cohort_sha or ""),
            staged_files=staged_files,
            target_spec=target_spec,
            evaluation_criteria=evaluation_criteria,
            contract_schemas=contract_schemas,
        )
    else:
        adapted = _adapt_structure_inference(
            staged_files=staged_files,
            request_doc=request_doc,
            target_spec=target_spec,
            evaluation_criteria=evaluation_criteria,
        )

    topo_cfg = gbe.extract_chemistry_and_thresholds(target_spec, evaluation_criteria)
    schema_errors = list(adapted.schema_validation.get("errors") or ())

    # Stage B: single unified EntityBundle verification core
    core = verify_observation_groups(
        adapted.groups,
        topo_cfg=topo_cfg,
        criteria_sha256=criteria_sha256,
        schema_errors=schema_errors,
        reference_structure_path=reference_structure_path,
    )

    if schema_errors:
        verdict = "UNASSESSED"
    elif core["any_contradicted"]:
        verdict = "VERIFIED" if core["any_eligible"] else "CONTRADICTED"
    elif core["any_eligible"]:
        verdict = "VERIFIED"
    elif adapted.candidate_count == 0:
        verdict = "NATIVE_EMPTY_COHORT"
    elif core["any_unassessed"]:
        verdict = "UNASSESSED"
    else:
        verdict = "UNASSESSED"

    layer1: dict[str, Any] = {
        "verifier": eff_verifier_id,
        "verifier_library": "gx-bio-entity",
        "verifier_library_sha256": lib_sha,
        "verifier_digest_spec": digest_spec,
        "member_entity_digest_version": gbe.ENTITY_DIGEST_VERSION,
        "input_adapter": adapted.input_mode,
        "chemistry": topo_cfg["chemistry"],
        "thresholds_applied": {
            "bond_range_angstrom": list(topo_cfg["bond_range_angstrom"]),
            "amide_angle_range_deg": list(topo_cfg["amide_angle_range_deg"]),
            "min_abs_volume": topo_cfg["min_abs_volume"],
            "clash_cutoff_angstrom": topo_cfg["clash_cutoff_angstrom"],
            "require_struct_conn": topo_cfg["require_struct_conn"],
            "expected_construct_length": topo_cfg["expected_construct_length"],
        },
        "target_spec_present": target_spec is not None,
        "evaluation_criteria_present": evaluation_criteria is not None,
        "criteria_sha256": criteria_sha256 or None,
        "reference_structure_present": bool(reference_structure_path),
        "request_present": adapted.request_present,
    }
    if adapted.cohort_output_name is not None:
        layer1["cohort_output_name"] = adapted.cohort_output_name
        layer1["cohort_sha256"] = adapted.cohort_sha256

    return {
        "schema": "gx.sci_verification_receipt/1",
        "job_id": job_id,
        "run_id": run_id,
        "capability": capability,
        "operator_version": eff_operator_version,
        "verifier_library_sha256": lib_sha,
        "verifier_digest_spec": digest_spec,
        "overall_scientific_verdict": verdict,
        "published_outputs": published,
        "observations_summary": core["observations_summary"],
        "layer1_frozen_intent": layer1,
        "layer2_model_actual_read": adapted.layer2_model_actual_read,
        "layer3_coordinate_recomputation": core["layer3"],
        "schema_validation": adapted.schema_validation,
        "consumption_eligibility": core["consumption_eligibility"],
    }


def verify_staged_job_v4(
    *,
    job_id: str,
    run_id: str,
    capability: str,
    staged_files: Mapping[str, tuple[Path, str]],
    target_spec: Mapping[str, Any] | None = None,
    evaluation_criteria: Mapping[str, Any] | None = None,
    criteria_sha256: str = "",
    reference_structure_path: str | Path | None = None,
    request_doc: Any = None,
    selected_target_chain: str | None = None,
    contract_schemas: Mapping[str, Any] | None = None,
    pkg_digest_helper: Mapping[str, Any] | None = None,
    verifier_id: str | None = None,
    operator_version: str | None = None,
) -> dict[str, Any]:
    """Fail-closed plural-chain v4 verification reusing the unified EntityBundle Stage A/B core."""
    from .verify_cli import _compute_library_digest

    eff_verifier_id = verifier_id or VERIFIER_ID_V4
    eff_operator_version = operator_version or OPERATOR_VERSION_V4
    lib_sha, digest_spec = _compute_library_digest(pkg_digest_helper)
    published = [
        {"output_name": name, "sha256": str(sha)}
        for name, (_, sha) in sorted(staged_files.items())
    ]

    cohort_name, cohort_path, cohort_sha = _find_staged(staged_files, "candidate-cohort.json")
    if cohort_path is not None and cohort_path.is_file() and cohort_name is not None:
        adapted = _adapt_candidate_cohort(
            cohort_name=cohort_name,
            cohort_path=cohort_path,
            cohort_sha=str(cohort_sha or ""),
            staged_files=staged_files,
            target_spec=target_spec,
            evaluation_criteria=evaluation_criteria,
            contract_schemas=contract_schemas,
            reference_structure_path=reference_structure_path,
            selected_target_chain=selected_target_chain,
            plural_mode=True,
        )
    else:
        adapted = _adapt_structure_inference(
            staged_files=staged_files,
            request_doc=request_doc,
            target_spec=target_spec,
            evaluation_criteria=evaluation_criteria,
        )

    topo_cfg = gbe.extract_chemistry_and_thresholds(target_spec, evaluation_criteria)
    schema_errors = list(adapted.schema_validation.get("errors") or ())

    core = verify_observation_groups(
        adapted.groups,
        topo_cfg=topo_cfg,
        criteria_sha256=criteria_sha256,
        schema_errors=schema_errors,
        reference_structure_path=reference_structure_path,
        plural_mode=True,
    )

    if schema_errors:
        verdict = "UNASSESSED"
    elif core["any_contradicted"]:
        verdict = "VERIFIED" if core["any_eligible"] else "CONTRADICTED"
    elif core["any_eligible"]:
        verdict = "VERIFIED"
    elif adapted.candidate_count == 0:
        verdict = "NATIVE_EMPTY_COHORT"
    elif core["any_unassessed"]:
        verdict = "UNASSESSED"
    else:
        verdict = "UNASSESSED"

    layer1: dict[str, Any] = {
        "verifier": eff_verifier_id,
        "verifier_mode": "v4",
        "verifier_library": "gx-bio-entity",
        "gx_bio_entity_version": gbe.VERSION,
        "verifier_library_sha256": lib_sha,
        "verifier_digest_spec": digest_spec,
        "member_entity_digest_version": MULTICHAIN_ENTITY_DIGEST_VERSION,
        "input_adapter": adapted.input_mode,
        "chemistry": topo_cfg["chemistry"],
        "thresholds_applied": {
            "bond_range_angstrom": list(topo_cfg["bond_range_angstrom"]),
            "amide_angle_range_deg": list(topo_cfg["amide_angle_range_deg"]),
            "min_abs_volume": topo_cfg["min_abs_volume"],
            "clash_cutoff_angstrom": topo_cfg["clash_cutoff_angstrom"],
            "max_peptide_bond_angstrom": 2.0,
            "require_struct_conn": topo_cfg["require_struct_conn"],
            "expected_construct_length": topo_cfg["expected_construct_length"],
        },
        "target_spec_present": target_spec is not None,
        "evaluation_criteria_present": evaluation_criteria is not None,
        "criteria_sha256": criteria_sha256 or None,
        "reference_structure_present": bool(reference_structure_path),
        "request_present": adapted.request_present,
    }
    if adapted.cohort_output_name is not None:
        layer1["cohort_output_name"] = adapted.cohort_output_name
        layer1["cohort_sha256"] = adapted.cohort_sha256

    return {
        "schema": "gx.sci_verification_receipt/1",
        "job_id": job_id,
        "run_id": run_id,
        "capability": capability,
        "operator_version": eff_operator_version,
        "verifier_library_sha256": lib_sha,
        "verifier_digest_spec": digest_spec,
        "overall_scientific_verdict": verdict,
        "published_outputs": published,
        "observations_summary": core["observations_summary"],
        "layer1_frozen_intent": layer1,
        "layer2_model_actual_read": adapted.layer2_model_actual_read,
        "layer3_coordinate_recomputation": core["layer3"],
        "schema_validation": adapted.schema_validation,
        "consumption_eligibility": core["consumption_eligibility"],
    }
