"""Unified single entry point for ALL structural-biology plugins in GX.

Instead of each plugin (NACraft, RFDpoly, NA-MPNN, AF3, Protenix, Boltz-2, future models)
re-implementing TargetSpec loading, molecular-instance extraction, reconciliation, interface
physics, and downstream request projection, every plugin calls two uniform functions:

  1. `prepare_target_inputs(...)`  — unified input object binding (structure + TargetSpec -> BoundSelection)
  2. `reconcile_and_handoff(...)`  — unified post-model reconciliation, interface metrics & AF3/Protenix projection

Combined with `build_cohort_v4(...)`, `publish_top_candidate_bundle(...)`, and the single
independent verifier plugin `org.gx.bio-verifier@1.0.0`, adding any new structural biology
model requires zero `gx_core/` changes and zero duplicated structural plumbing.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

from .bundle import parse_structure
from .geometry import check_receptor_conservation, compute_interface_metrics
from .handoff import serialize_af3_request, serialize_protenix_request
from .select import BoundEntity, BoundSelection, LocalCCDLookup, select_bound_entities


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_json_atomic(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _load_target_spec_doc(path: str | Path | None) -> tuple[dict[str, Any] | None, list[str], list[Any], str | None]:
    if path is None:
        return None, [], [], None
    p = Path(path)
    if not p.is_file() or p.suffix.lower() != ".json":
        return None, [], [], None
    doc = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        return None, [], [], None
    chains: list[str] = []
    if isinstance(doc.get("entities"), list):
        for ent in doc["entities"]:
            if not isinstance(ent, Mapping):
                continue
            role = str(ent.get("role") or "receptor").strip().lower()
            if role in ("binder", "design", "designed", "aptamer", "candidate"):
                continue
            cid = str(ent.get("chain") or ent.get("auth_asym_id") or ent.get("chain_id") or "").strip()
            if cid and cid not in chains:
                chains.append(cid)
    if not chains:
        raw_tc = doc.get("target_chains") or doc.get("target_chain_id") or doc.get("target_chain")
        if isinstance(raw_tc, str):
            chains = [x.strip() for x in raw_tc.split(",") if x.strip()]
        elif isinstance(raw_tc, (list, tuple)):
            chains = [str(x).strip() for x in raw_tc if str(x).strip()]
    hs_raw = doc.get("hotspot_residues")
    if hs_raw is None:
        hs_raw = doc.get("hotspots")
    if not hs_raw:
        for ent in doc.get("entities") or []:
            if isinstance(ent, dict) and str(ent.get("role") or "").lower() in ("target", "receptor"):
                ent_hs = ent.get("hotspot_residues") or ent.get("hotspots")
                if ent_hs:
                    hs_raw = ent_hs
                    break
    hs: list[Any] = []
    if isinstance(hs_raw, list):
        for item in hs_raw:
            if isinstance(item, dict):
                hs.append(dict(item))
            elif str(item).strip():
                hs.append(str(item).strip())
    elif isinstance(hs_raw, str):
        hs = [x.strip() for x in hs_raw.split(",") if x.strip()]
    target_id = str(doc.get("target_id") or "").strip() or None
    return doc, chains, hs, target_id


def prepare_target_inputs(
    *,
    structure_path: str | Path | None = None,
    target_spec_path: str | Path | None = None,
    target_spec: Mapping[str, Any] | None = None,
    target_chain: str = "",
    target_chains: Sequence[str] = (),
    ccd_pkl_path: str | Path | None = None,
) -> dict[str, Any]:
    """Unified input binding for any structural-biology generator or evaluator."""
    spec_doc: dict[str, Any] | None
    spec_chains: list[str]
    hotspots: list[Any]
    target_id: str | None
    if target_spec is not None:
        spec_doc = dict(target_spec)
        spec_chains, hotspots, target_id = [], [], (str(spec_doc.get("target_id") or "").strip() or None)
    else:
        spec_doc, spec_chains, hotspots, target_id = _load_target_spec_doc(target_spec_path)

    result: dict[str, Any] = {
        "target_spec": spec_doc,
        "target_chains": list(spec_chains),
        "hotspots": hotspots,
        "target_id": target_id,
        "selection": None,
        "target_entities": [],
        "source_chain_map": {},
        "resolved_instances": [],
    }
    if structure_path is None or not Path(structure_path).is_file():
        return result

    bundle = parse_structure(structure_path)
    explicit_chains: list[str] = []
    if target_chain.strip():
        explicit_chains = [x.strip() for x in target_chain.split(",") if x.strip()]
    elif target_chains and not spec_doc:
        explicit_chains = [str(c).strip() for c in target_chains if str(c).strip()]
    elif spec_chains and not spec_doc:
        explicit_chains = list(spec_chains)

    ccd_lookup = LocalCCDLookup(ccd_pkl_path) if ccd_pkl_path else LocalCCDLookup(None)
    sel = select_bound_entities(
        bundle,
        target_chains=explicit_chains,
        target_spec=spec_doc if not explicit_chains else None,
        ccd_lookup=ccd_lookup,
    )
    if sel.unresolved_reasons:
        raise ValueError(f"Unresolved target entities in {structure_path}: {', '.join(sel.unresolved_reasons)}")

    entities: list[tuple[str, str]] = []
    source_chain_for_idx: dict[str, str] = {}
    resolved_rows: list[dict[str, Any]] = []
    for ent in sel.receptors():
        if ent.entity_kind == "ligand":
            if ent.smiles:
                mol_type, val = "ligand", ent.smiles
            elif ent.ccd_codes:
                mol_type, val = "ccd", ent.ccd_codes[0]
            else:
                raise ValueError(f"Ligand target {ent.output_chain_id} lacks both CCD and SMILES")
        else:
            mol_type = str(ent.polymer_type or "protein")
            val = ent.sequence
        entities.append((mol_type, val))
        if ent.source_auth_asym_id:
            source_chain_for_idx[str(len(entities) - 1)] = ent.source_auth_asym_id
        resolved_rows.append({
            "mol_type": mol_type,
            "value": val,
            "source_chain_id": ent.source_auth_asym_id,
            "coord_chain_id": ent.instance.auth_asym_id if ent.instance else ent.source_auth_asym_id,
            "label_asym_id": ent.source_label_asym_id,
            "instance_key": ent.instance.instance_key if ent.instance else None,
        })
    result.update(
        selection=sel,
        target_entities=entities,
        source_chain_map=source_chain_for_idx,
        resolved_instances=resolved_rows,
    )
    return result


def reconcile_and_handoff(
    structure_path: str | Path,
    *,
    name: str,
    required_entities: Sequence[Mapping[str, Any]] | None = None,
    target_spec: Mapping[str, Any] | None = None,
    binder_chains: Sequence[str] = (),
    receptor_chains: Sequence[str] = (),
    sequence_overrides: Mapping[str, str] | None = None,
    msa_index: Mapping[str, Any] | None = None,
    seed: int = 1,
    seeds: Sequence[int] | None = None,
    ccd_pkl_path: str | Path | None = None,
    ccd_lookup: LocalCCDLookup | None = None,
    out_dir: str | Path | None = None,
    handoff_dir: str | Path | None = None,
    state_index: int = 0,
    clash_cutoff: float = 2.0,
) -> dict[str, Any]:
    """Unified single-pass reconciliation, interface geometry, and AF3/Protenix handoff projection."""
    if ccd_lookup is None:
        if ccd_pkl_path is not None and Path(ccd_pkl_path).is_file():
            ccd_lookup = LocalCCDLookup(ccd_pkl_path)
        else:
            cache_dir = os.environ.get("NACRAFT_BOLTZ_CACHE")
            ccd_lookup = LocalCCDLookup(Path(cache_dir) / "ccd.pkl") if (cache_dir and (Path(cache_dir) / "ccd.pkl").is_file()) else LocalCCDLookup(None)

    bundle = parse_structure(structure_path)
    selection = select_bound_entities(
        bundle,
        required_entities=required_entities,
        target_spec=target_spec,
        binder_chains=binder_chains,
        target_chains=receptor_chains,
        ccd_lookup=ccd_lookup,
    )
    if sequence_overrides:
        new_ents = []
        for e in selection.entities:
            if e.entity_kind == "polymer" and e.output_chain_id in sequence_overrides and sequence_overrides[e.output_chain_id]:
                seq = str(sequence_overrides[e.output_chain_id]).strip().upper()
                new_ents.append(BoundEntity(
                    output_chain_id=e.output_chain_id,
                    role=e.role,
                    entity_kind=e.entity_kind,
                    polymer_type=e.polymer_type,
                    sequence=seq,
                    ccd_codes=e.ccd_codes,
                    smiles=e.smiles,
                    source_auth_asym_id=e.source_auth_asym_id,
                    source_label_asym_id=e.source_label_asym_id,
                    instance=e.instance,
                    identity_status=e.identity_status,
                    identity_detail=e.identity_detail,
                    conserved=e.conserved,
                    mutation_count=e.mutation_count,
                    auto_generated_complement=e.auto_generated_complement,
                ))
            else:
                new_ents.append(e)
        selection = BoundSelection(
            bundle=selection.bundle,
            entities=tuple(new_ents),
            target_chain_map=selection.target_chain_map,
            target_subchain_map=selection.target_subchain_map,
            unresolved_reasons=selection.unresolved_reasons,
        )

    chain_manifest = selection.manifest_list()
    rec_cons = check_receptor_conservation(selection)
    entity_mismatches = [
        f"{e['chain_id']}:{e.get('mismatch_detail') or 'coordinate_mismatch'}"
        for e in chain_manifest if e.get("coordinate_mismatch")
    ]
    entity_unverified = [
        f"{e['chain_id']}:{e.get('unverified_detail') or 'identity_unverified'}"
        for e in chain_manifest if e.get("identity_unverified")
    ]
    if bundle.non_finite_atom_count > 0:
        entity_mismatches.append(f"non_finite_atoms:{bundle.non_finite_atom_count}")

    af3_req, af3_skip, af3_msa_acc = serialize_af3_request(
        selection, name=name, seed=seed, seeds=seeds, msa_index=msa_index
    )
    ptx_req, ptx_skip = serialize_protenix_request(selection, name=name)

    af3_rel = af3_sha = ptx_rel = ptx_sha = None
    if handoff_dir is not None:
        hdir = Path(handoff_dir)
        odir = Path(out_dir) if out_dir is not None else hdir.parent
        if af3_req is not None:
            p = hdir / f"{name}_af3.json"
            _write_json_atomic(p, af3_req)
            af3_rel, af3_sha = str(p.relative_to(odir)), _sha256_file(p)
        if ptx_req is not None:
            p = hdir / f"{name}_protenix.json"
            _write_json_atomic(p, ptx_req)
            ptx_rel, ptx_sha = str(p.relative_to(odir)), _sha256_file(p)

    iface = compute_interface_metrics(selection, clash_cutoff_angstrom=clash_cutoff)
    if iface["binder_heavy_atoms"] == 0 and iface["receptor_heavy_atoms"] == 0:
        iface = None
    else:
        iface["binder_chain"] = iface["binder_chains"][0] if iface["binder_chains"] else "A"
        iface["polymer_receptor_chains"] = [
            e.output_chain_id for e in selection.receptors() if e.entity_kind == "polymer" and e.instance is not None
        ]
        iface["non_polymer_receptor_chains"] = [
            e.output_chain_id for e in selection.receptors() if e.entity_kind != "polymer" and e.instance is not None
        ]

    rec_ids = [e.output_chain_id for e in selection.receptors()]
    binders = selection.binders()
    b_inst = binders[0].instance if binders else None
    cm_state: dict[str, Any] = {
        "receptor_chains": rec_ids,
        "binder_chain": binders[0].output_chain_id if binders else "A",
    }
    if state_index == 0:
        if selection.target_chain_map:
            cm_state["target_chain_map"] = dict(selection.target_chain_map)
        if selection.target_subchain_map:
            cm_state["target_subchain_map"] = dict(selection.target_subchain_map)

    return {
        "parsed": bundle,
        "selection": selection,
        "chains": chain_manifest,
        "chain_manifest": chain_manifest,
        "receptor_conservation": rec_cons["receptors"],
        "receptor_conservation_summary": rec_cons,
        "entity_mismatches": entity_mismatches,
        "entity_unverified": entity_unverified,
        "non_finite_atoms": bundle.non_finite_atom_count,
        "chain_mapping": cm_state,
        "interface": iface,
        "valid_backbone_fraction": b_inst.valid_backbone_fraction if b_inst is not None else None,
        "valid_sidechain_atom_fraction": b_inst.valid_sidechain_atom_fraction if b_inst is not None else None,
        "af3_request": af3_req,
        "af3_skip_reason": af3_skip,
        "af3_msa_accounting": af3_msa_acc,
        "protenix_request": ptx_req,
        "protenix_skip_reason": ptx_skip,
        "handoff_requests": {
            "af3_path": af3_rel,
            "af3_sha256": af3_sha,
            "af3_skip_reason": af3_skip,
            "af3_msa_accounting": af3_msa_acc,
            "protenix_path": ptx_rel,
            "protenix_sha256": ptx_sha,
            "protenix_skip_reason": ptx_skip,
        },
    }
