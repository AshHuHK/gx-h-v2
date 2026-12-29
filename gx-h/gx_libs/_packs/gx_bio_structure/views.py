"""gx_bio_structure Views 1-3: Structure (bio.structure/1), Target (bio.target/1), Features (bio.features/1).

Runs ONLY inside isolated `-I -B` DomainPack worker subprocesses with Gemmi + gx_bio_entity.
Closes historical bio failure classes #1, #2, #3, and #4.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

import gemmi
import gx_bio_entity as gbe

_A3M_HEADER_RE = re.compile(r"^#([0-9,]+)\s+([0-9,]+)\s*$")
_CANONICAL_AA = frozenset("ACDEFGHIKLMNPQRSTVWY")


def _canon_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _preserve_unknown(raw_doc: Mapping[str, Any], known: dict[str, Any]) -> dict[str, Any]:
    out = dict(known)
    extras = {k: v for k, v in raw_doc.items() if k not in out}
    if extras:
        out["unknown_fields"] = extras
    return out


# ---------------------------------------------------------------- View 1: Structure (bio.structure/1) — Bug #1


def _detect_structure_fmt(path: Path) -> str:
    low = path.name.lower()
    if low.endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")):
        return "cif"
    if low.endswith((".pdb", ".pdb.gz")):
        return "pdb"
    head = path.read_bytes()[:4096].decode("utf-8", errors="replace")
    if head.lstrip().startswith("data_") or "_atom_site." in head:
        return "cif"
    return "pdb"


def _read_gemmi_any(path: Path) -> tuple[gemmi.Structure, str]:
    fmt = _detect_structure_fmt(path)
    raw = path.read_bytes()
    if path.name.lower().endswith(".gz"):
        import gzip
        raw = gzip.decompress(raw)
    text = raw.decode("utf-8", errors="replace")
    if fmt == "cif":
        doc = gemmi.cif.read_string(text)
        st = gemmi.make_structure_from_block(doc.sole_block())
        if len(st) == 0:
            st = gemmi.read_structure(str(path))
        return st, "cif"
    return gemmi.read_pdb_string(text), "pdb"


def _extract_gemmi_meta(path: Path, model_name: str | None = None) -> dict[str, Any]:
    """Read entity_id, assemblies, altlocs, and missing entity positions natively via Gemmi."""
    st, _fmt = _read_gemmi_any(path)
    if len(st) > 0:
        has_sub = any(bool((r.subchain or "").strip()) for c in st[0] for r in c)
        if not has_sub:
            st.setup_entities()
            st.assign_subchains(force=False)
    assemblies = [str(a.name) for a in st.assemblies if getattr(a, "name", None)] or ["1"]
    if len(st) == 0:
        return {"assemblies": assemblies, "subchain_entity": {}, "ligand_entity": {}, "altlocs": {}, "missing_positions": {}}

    chosen = st[0]
    if model_name is not None:
        want = str(model_name).strip()
        for m in st:
            if str(getattr(m, "num", 1)) == want:
                chosen = m
                break

    subchain_entity: dict[tuple[str, str], str] = {}
    ligand_entity: dict[tuple[str, str, int, str, str], str] = {}
    altlocs: dict[str, list[str]] = {}
    missing_positions: dict[str, list[int]] = {}

    for chain in chosen:
        auth = chain.name.strip()
        seen_sub_seq: dict[str, set[int]] = {}
        poly_sub_ids: set[str] = set()
        for res in chain:
            if res.is_water():
                continue
            sub = (res.subchain or "").strip() or auth
            ent_id = str(res.entity_id or "").strip()
            if not ent_id:
                sub_span = chain.get_subchain(sub) if sub else chain.get_polymer()
                ent = st.get_entity_of(sub_span) if len(sub_span) > 0 else None
                ent_id = str(ent.name) if ent is not None and getattr(ent, "name", None) else "1"
            comp = res.name.strip().upper()
            seq_num = int(res.seqid.num)
            icode = (res.seqid.icode or "").strip()
            if res.entity_type == gemmi.EntityType.NonPolymer or res.het_flag == "H":
                ligand_entity[(auth, sub, seq_num, icode, comp)] = ent_id
            else:
                poly_sub_ids.add(sub)
                subchain_entity.setdefault((auth, sub), ent_id)
                if isinstance(res.label_seq, int) and res.label_seq > 0:
                    seen_sub_seq.setdefault(sub, set()).add(int(res.label_seq))
            alts = sorted({(a.altloc or "").strip() for a in res if (a.altloc or "").strip() not in ("", "\x00")})
            if alts:
                altlocs[f"{sub}:{seq_num}{icode}"] = alts

        # Compare observed label_seq against each specific subchain's entity.full_sequence!
        for sub in sorted(poly_sub_ids):
            sub_span = chain.get_subchain(sub)
            ent = st.get_entity_of(sub_span) if len(sub_span) > 0 else None
            if ent is not None and ent.full_sequence:
                obs = seen_sub_seq.get(sub, set())
                if obs:
                    miss = [i for i in range(1, len(ent.full_sequence) + 1) if i not in obs]
                    if miss:
                        missing_positions[sub] = miss

    assembly_subchains: dict[str, set[str]] = {}
    assembly_chains: dict[str, set[str]] = {}
    for a in st.assemblies:
        aname = str(getattr(a, "name", "") or "").strip()
        if not aname:
            continue
        scs = assembly_subchains.setdefault(aname, set())
        chs = assembly_chains.setdefault(aname, set())
        for g in getattr(a, "generators", ()) or ():
            for sc in getattr(g, "subchains", ()) or ():
                if sc:
                    scs.add(str(sc).strip())
            for ch in getattr(g, "chains", ()) or ():
                if ch:
                    chs.add(str(ch).strip())

    # Also read mmCIF `_pdbx_struct_assembly_gen` directly via gemmi.cif so minimal mmCIFs without full oper_list work!
    if _fmt == "cif":
        try:
            raw_b = path.read_bytes()
            if path.name.lower().endswith(".gz"):
                import gzip
                raw_b = gzip.decompress(raw_b)
            doc = gemmi.cif.read_string(raw_b.decode("utf-8", errors="replace"))
            if len(doc) > 0:
                tbl = doc[0].find("_pdbx_struct_assembly_gen.", ["assembly_id", "asym_id_list"])
                for row in tbl:
                    aid = gemmi.cif.as_string(row[0]).strip()
                    alist = gemmi.cif.as_string(row[1]).strip()
                    if aid and alist and alist not in (".", "?"):
                        scs = assembly_subchains.setdefault(aid, set())
                        for tok in alist.split(","):
                            t = tok.strip()
                            if t:
                                scs.add(t)
                        if aid not in assemblies:
                            assemblies.append(aid)
        except Exception:
            pass

    if assembly_subchains or assembly_chains:
        assemblies = sorted(set(assembly_subchains) | set(assembly_chains))

    return {
        "assemblies": assemblies,
        "assembly_subchains": assembly_subchains,
        "assembly_chains": assembly_chains,
        "subchain_entity": subchain_entity,
        "ligand_entity": ligand_entity,
        "altlocs": altlocs,
        "missing_positions": missing_positions,
    }


def build_structure_view(
    path: str | Path,
    *,
    raw_ref: str,
    model_name: str | None = None,
    assembly: str = "1",
    assembly_copy: str = "1",
) -> dict[str, Any]:
    """Build canonical `bio.structure/1` view keyed by (raw_ref, model, assembly, entity_id, label_asym_id)."""
    p = Path(path)
    fmt = _detect_structure_fmt(p)
    if p.name.lower().endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz", ".pdb", ".pdb.gz")):
        bundle = gbe.parse_structure(p, model_name=model_name)
    else:
        bundle = gbe.parse_structure_bytes(p.read_bytes(), fmt="mmcif" if fmt == "cif" else "pdb", model_name=model_name, source_label=str(p))
    gmeta = _extract_gemmi_meta(p, model_name=model_name)
    active_asm = str(assembly or (gmeta["assemblies"][0] if gmeta["assemblies"] else "1"))
    asm_sub_map = gmeta["assembly_subchains"]
    asm_ch_map = gmeta["assembly_chains"]
    has_asm_defs = bool(asm_sub_map or asm_ch_map)
    allowed_subchains: set[str] | None = None
    allowed_chains: set[str] | None = None
    if has_asm_defs:
        all_asm_names = set(asm_sub_map) | set(asm_ch_map)
        if active_asm not in all_asm_names:
            raise ValueError(f"unknown assembly {active_asm!r}; available={sorted(all_asm_names)}")
        allowed_subchains = asm_sub_map.get(active_asm) or set()
        allowed_chains = asm_ch_map.get(active_asm) or set()
    asm_tag = f"{active_asm}:{assembly_copy}"

    instances: list[dict[str, Any]] = []
    for inst in bundle.instances:
        if has_asm_defs:
            in_sub = bool(allowed_subchains and inst.label_asym_id in allowed_subchains)
            in_ch = bool(allowed_chains and inst.auth_asym_id in allowed_chains)
            if not (in_sub or in_ch):
                continue
        if inst.entity_kind == "polymer":
            ent_id = gmeta["subchain_entity"].get((inst.auth_asym_id, inst.label_asym_id), "1")
            cid = f"{raw_ref}::m={inst.model_name}::asm={asm_tag}::ent={ent_id}::label={inst.label_asym_id}"
        else:
            ent_id = gmeta["ligand_entity"].get(
                (inst.auth_asym_id, inst.label_asym_id, int(inst.seq_num or 0), inst.ins_code, inst.comp_id),
                "nonpoly",
            )
            cid = (
                f"{raw_ref}::m={inst.model_name}::asm={asm_tag}::ent={ent_id}"
                f"::label={inst.label_asym_id}::lig={inst.comp_id}:{inst.seq_num}{inst.ins_code}"
            )
        rec = {
            "instance_id": cid,
            "raw_ref": raw_ref,
            "model": inst.model_name,
            "assembly": active_asm,
            "assembly_copy": str(assembly_copy),
            "entity_id": ent_id,
            "label_asym_id": inst.label_asym_id,
            "auth_asym_id": inst.auth_asym_id,
            "entity_kind": inst.entity_kind,
            "polymer_type": inst.polymer_type,
            "sequence": inst.sequence,
            "comp_id": inst.comp_id,
            "resseq": inst.seq_num,
            "icode": inst.ins_code,
            "length": inst.length,
            "heavy_atom_count": inst.heavy_atom_count,
            "non_finite_atom_count": inst.non_finite_atom_count,
            "has_d_amino_acids": inst.has_d_amino_acids,
            "has_non_canonical_residues": inst.has_non_canonical_residues,
            "residue_ids": [list(r) for r in inst.residue_ids],
            "missing_positions": gmeta["missing_positions"].get(inst.label_asym_id, []),
        }
        instances.append(rec)

    # Order-invariant canonical sort by instance_id (reordering chains/rows in mmCIF never changes order!)
    instances.sort(key=lambda r: r["instance_id"])

    auth_index: dict[str, list[str]] = {}
    label_index: dict[str, list[str]] = {}
    for rec in instances:
        auth_index.setdefault(rec["auth_asym_id"], []).append(rec["instance_id"])
        label_index.setdefault(rec["label_asym_id"], []).append(rec["instance_id"])

    connections = [
        {
            "name": c.name,
            "conn_type": c.conn_type,
            "chain1": c.chain1, "seq1": c.seq1, "ins1": c.ins1, "comp1": c.comp1, "atom1": c.atom1,
            "chain2": c.chain2, "seq2": c.seq2, "ins2": c.ins2, "comp2": c.comp2, "atom2": c.atom2,
        }
        for c in bundle.connections
    ]

    return {
        "schema": "gx.bio.structure/1",
        "object_type": "bio.structure/1",
        "raw_ref": raw_ref,
        "raw_sha256": bundle.sha256,
        "format": bundle.format,
        "model_count": bundle.model_count,
        "selected_model": bundle.selected_model_name,
        "model_selection_source": bundle.model_selection_source,
        "assemblies": gmeta["assemblies"],
        "active_assembly": active_asm,
        "water_count": bundle.water_count,
        "non_finite_atom_count": bundle.non_finite_atom_count,
        "instances": instances,
        "auth_index": auth_index,
        "label_index": label_index,
        "altlocs": gmeta["altlocs"],
        "connections": connections,
    }


def resolve_structure_selector(structure_view: Mapping[str, Any], selector: str | Mapping[str, Any]) -> dict[str, Any]:
    """Resolve an instance selector without ever guessing on ambiguous author chain IDs."""
    instances = list(structure_view.get("instances") or ())
    by_id = {r["instance_id"]: r for r in instances}

    if isinstance(selector, str):
        sel = selector.strip()
        if sel in by_id:
            return {"status": "RESOLVED", "selector": sel, "instance": by_id[sel]}
        # Unify label & auth hits for bare string selector: if >1 distinct instance matches, NEVER guess first!
        seen_ids: set[str] = set()
        union_hits: list[dict[str, Any]] = []
        for r in instances:
            if r["label_asym_id"] == sel or r["auth_asym_id"] == sel:
                if r["instance_id"] not in seen_ids:
                    seen_ids.add(r["instance_id"])
                    union_hits.append(r)
        if len(union_hits) == 1:
            return {"status": "RESOLVED", "selector": sel, "instance": union_hits[0]}
        if len(union_hits) > 1:
            return {
                "status": "AMBIGUOUS",
                "selector": sel,
                "reason": "ambiguous_chain_selector",
                "candidates": [
                    {
                        "instance_id": r["instance_id"],
                        "label_asym_id": r["label_asym_id"],
                        "auth_asym_id": r["auth_asym_id"],
                        "entity_kind": r["entity_kind"],
                        "comp_id": r["comp_id"],
                        "resseq": r["resseq"],
                        "icode": r["icode"],
                        "heavy_atom_count": r["heavy_atom_count"],
                    }
                    for r in union_hits
                ],
            }
        return {"status": "NOT_FOUND", "selector": sel, "candidates": []}

    if isinstance(selector, Mapping):
        if selector.get("instance_id"):
            iid = str(selector["instance_id"]).strip()
            if iid in by_id:
                return {"status": "RESOLVED", "selector": dict(selector), "instance": by_id[iid]}
            return {"status": "NOT_FOUND", "selector": dict(selector), "candidates": []}
        cands = list(instances)
        for key in ("model", "assembly", "entity_id", "label_asym_id", "auth_asym_id", "entity_kind", "comp_id", "icode"):
            if selector.get(key) is not None:
                want = str(selector[key]).strip()
                cands = [r for r in cands if str(r.get(key) or "") == want]
        if selector.get("resseq") is not None:
            want_num = int(selector["resseq"])
            cands = [r for r in cands if r.get("resseq") == want_num]
        if len(cands) == 1:
            return {"status": "RESOLVED", "selector": dict(selector), "instance": cands[0]}
        if len(cands) > 1:
            return {
                "status": "AMBIGUOUS",
                "selector": dict(selector),
                "reason": "multiple_matching_instances",
                "candidates": [{"instance_id": r["instance_id"], "label_asym_id": r["label_asym_id"], "comp_id": r["comp_id"], "resseq": r["resseq"]} for r in cands],
            }
        return {"status": "NOT_FOUND", "selector": dict(selector), "candidates": []}

    raise TypeError(f"selector must be str or Mapping, got {type(selector).__name__}")


def read_structure(req: Mapping[str, Any]) -> dict[str, Any]:
    params = dict(req.get("params") or {})
    view = build_structure_view(
        req["raw_path"],
        raw_ref=str(req["raw_ref"]),
        model_name=params.get("model_name"),
        assembly=str(params.get("assembly") or "1"),
    )
    if "resolve_selector" in params:
        view["selector_resolution"] = resolve_structure_selector(view, params["resolve_selector"])
    return view


# ---------------------------------------------------------------- View 2: Target (bio.target/1) — Bugs #2 & #3


def _normalize_chirality(inst: Mapping[str, Any]) -> str:
    raw = str(inst.get("chirality") or "").strip().upper()
    if raw in ("L", "D", "MIXED", "ACHIRAL"):
        return raw
    mods = inst.get("modifications") or ()
    comp_ids = inst.get("comp_ids") or ()
    has_d = any(
        (isinstance(m, Mapping) and str(m.get("chirality") or "").upper() == "D")
        or (isinstance(m, Mapping) and gemmi.find_tabulated_residue(str(m.get("ccd") or "")).kind == gemmi.ResidueKind.AAD)
        for m in mods
    ) or any(gemmi.find_tabulated_residue(str(c)).kind == gemmi.ResidueKind.AAD for c in comp_ids)
    if inst.get("entity_kind") == "ligand":
        return "ACHIRAL"
    return "MIXED" if has_d else "L"


def build_target_view(doc: Mapping[str, Any], *, raw_ref: str) -> dict[str, Any]:
    """Build canonical `bio.target/1` with ordered roles, mixed chemistry, chirality & covalent bonds."""
    raw_items = doc.get("instances") or doc.get("entities") or ()
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("bio.target/1 requires a non-empty 'instances' or 'entities' list")

    instances: list[dict[str, Any]] = []
    binder_chains: list[str] = []
    receptor_chains: list[str] = []
    seen_iids: set[str] = set()
    copy_counter: dict[str, int] = {}

    for idx, raw in enumerate(raw_items):
        if not isinstance(raw, Mapping):
            raise ValueError(f"target instance[{idx}] must be an object")
        role = str(raw.get("role") or "target").strip().lower()
        cid = str(raw.get("chain_id") or raw.get("chain") or raw.get("id") or f"C{idx + 1}").strip()
        ent_id = str(raw.get("entity_id") or cid).strip()
        copy_idx = int(raw.get("copy_index") if raw.get("copy_index") is not None else copy_counter.get(ent_id, 0))
        copy_counter[ent_id] = max(copy_counter.get(ent_id, 0), copy_idx + 1)
        iid = str(raw.get("instance_id") or f"{ent_id}:{role}:{copy_idx}:{cid}").strip()
        if iid in seen_iids:
            raise ValueError(f"duplicate target instance_id {iid!r}")
        seen_iids.add(iid)

        raw_kind = str(raw.get("entity_kind") or raw.get("molecule") or raw.get("type") or "protein").strip().lower()
        if raw_kind in ("ligand", "small_molecule", "ion", "cofactor"):
            entity_kind, polymer_type = "ligand", None
        elif raw_kind in ("protein", "rna", "dna"):
            entity_kind, polymer_type = "polymer", raw_kind
        elif raw_kind == "polymer":
            entity_kind = "polymer"
            polymer_type = str(raw.get("polymer_type") or "protein").strip().lower()
        else:
            raise ValueError(f"unsupported entity_kind/molecule {raw_kind!r} on instance {iid!r}")

        seq = str(raw.get("sequence") or "").strip().upper()
        ccds = [str(x).strip().upper() for x in (raw.get("ccd_codes") or ([raw["ccd"]] if raw.get("ccd") else [])) if str(x).strip()]
        smiles = str(raw.get("smiles") or "").strip() or None
        mods = [dict(m) for m in (raw.get("modifications") or ()) if isinstance(m, Mapping)]
        comp_ids = [str(c).strip().upper() for c in (raw.get("comp_ids") or ()) if str(c).strip()]
        covalent_links = [dict(lk) for lk in (raw.get("covalent_links") or ()) if isinstance(lk, Mapping)]
        chirality = _normalize_chirality({**raw, "entity_kind": entity_kind, "modifications": mods, "comp_ids": comp_ids})

        if entity_kind == "polymer" and not seq:
            raise ValueError(f"polymer target instance {iid!r} requires non-empty sequence")
        if entity_kind == "ligand" and not ccds and not smiles:
            raise ValueError(f"ligand target instance {iid!r} requires ccd_codes or smiles")

        rec = {
            "instance_id": iid,
            "entity_id": ent_id,
            "role": role,
            "copy_index": copy_idx,
            "chain_id": cid,
            "source_chain_id": str(raw.get("source_chain_id") or cid).strip(),
            "entity_kind": entity_kind,
            "polymer_type": polymer_type,
            "sequence": seq,
            "comp_ids": comp_ids,
            "ccd_codes": ccds,
            "smiles": smiles,
            "modifications": mods,
            "chirality": chirality,
            "covalent_links": covalent_links,
            "hotspots": list(raw.get("hotspots") or ()),
            "chain_map": dict(raw.get("chain_map") or {}),
        }
        instances.append(rec)
        if role == "binder":
            binder_chains.append(cid)
        elif role in ("receptor", "target", "antigen"):
            receptor_chains.append(cid)

    # Top-level binder_chains / receptor_chains MUST NOT silently narrow or contradict instance roles!
    if "binder_chains" in doc and doc["binder_chains"] is not None:
        if not isinstance(doc["binder_chains"], list):
            raise ValueError("bio.target/1 binder_chains must be a list")
        decl_binders = [str(c).strip() for c in doc["binder_chains"] if str(c).strip()]
        if binder_chains and (len(decl_binders) != len(binder_chains) or set(decl_binders) != set(binder_chains)):
            raise ValueError(
                f"target_binder_chains_conflict_with_instances: top_level={decl_binders}, instances={binder_chains}"
            )
    else:
        decl_binders = list(binder_chains)

    if "receptor_chains" in doc and doc["receptor_chains"] is not None:
        if not isinstance(doc["receptor_chains"], list):
            raise ValueError("bio.target/1 receptor_chains must be a list")
        decl_receptors = [str(c).strip() for c in doc["receptor_chains"] if str(c).strip()]
        if receptor_chains and (len(decl_receptors) != len(receptor_chains) or set(decl_receptors) != set(receptor_chains)):
            raise ValueError(
                f"target_receptor_chains_conflict_with_instances: top_level={decl_receptors}, instances={receptor_chains}"
            )
    else:
        decl_receptors = list(receptor_chains)

    # Chemistry-aware canonical key: strictly distinguishes L vs D and cyclic vs open!
    key_payload = [
        {
            "role": r["role"],
            "entity_kind": r["entity_kind"],
            "polymer_type": r["polymer_type"],
            "sequence": r["sequence"],
            "comp_ids": r["comp_ids"],
            "ccd_codes": r["ccd_codes"],
            "smiles": r["smiles"],
            "modifications": r["modifications"],
            "chirality": r["chirality"],
            "covalent_links": r["covalent_links"],
        }
        for r in instances
    ]
    # Also attach Duval cyclic canonical key when a single cyclic peptide binder is present
    cyclic_keys: dict[str, str] = {}
    for r in instances:
        if r["entity_kind"] == "polymer" and r["covalent_links"]:
            chem = str(r["covalent_links"][0].get("chemistry") or "head_to_tail_amide")
            if r["comp_ids"]:
                cyclic_keys[r["instance_id"]] = gbe.canonical_cyclic_key(r["sequence"], chemistry=chem, comp_ids=r["comp_ids"])
            else:
                cyclic_keys[r["instance_id"]] = f"{r['chirality']}:{gbe.canonical_cyclic_key(r['sequence'], chemistry=chem)}"

    known = {
        "schema": "gx.bio.target/1",
        "object_type": "bio.target/1",
        "raw_ref": raw_ref,
        "target_id": str(doc.get("target_id") or "target"),
        "instances": instances,
        "binder_chains": decl_binders,
        "receptor_chains": decl_receptors,
        "hotspots": list(doc.get("hotspots") or doc.get("hotspot_residues") or ()),
        "chain_map": dict(doc.get("chain_map") or doc.get("target_chain_map") or {}),
        "canonical_target_key": _canon_sha256(key_payload),
        "cyclic_canonical_keys": cyclic_keys,
    }
    return _preserve_unknown(doc, known)


_L_AA_1TO3 = {
    "A": "ALA", "C": "CYS", "D": "ASP", "E": "GLU", "F": "PHE", "G": "GLY", "H": "HIS",
    "I": "ILE", "K": "LYS", "L": "LEU", "M": "MET", "N": "ASN", "P": "PRO", "Q": "GLN",
    "R": "ARG", "S": "SER", "T": "THR", "V": "VAL", "W": "TRP", "Y": "TYR",
}
_D_AA_1TO3 = {
    "A": "DAL", "C": "DCY", "D": "DAS", "E": "DGL", "F": "DPN", "G": "GLY", "H": "DHI",
    "I": "DIL", "K": "DLY", "L": "DLE", "M": "MED", "N": "DSG", "P": "DPR", "Q": "DGN",
    "R": "DAR", "S": "DSN", "T": "DTH", "V": "DVA", "W": "DTR", "Y": "DTY",
}


def _expected_comp_ids_for_instance(inst: Mapping[str, Any]) -> tuple[list[str] | None, str | None]:
    """Resolve full per-residue expected CCD comp_ids for chirality readback (handles D, MIXED, modifications)."""
    explicit = [str(c).strip().upper() for c in (inst.get("comp_ids") or ()) if str(c).strip()]
    if explicit:
        return explicit, None
    seq = str(inst.get("sequence") or "").strip().upper()
    if not seq or inst.get("polymer_type") != "protein":
        return None, None
    chirality = str(inst.get("chirality") or "L").strip().upper()
    table = _D_AA_1TO3 if chirality == "D" else _L_AA_1TO3
    comps: list[str] = []
    for ch in seq:
        if ch not in table:
            return None, f"unknown_amino_acid_for_chirality:{ch}"
        comps.append(table[ch])
    for m in inst.get("modifications") or ():
        if not isinstance(m, Mapping) or m.get("position") is None:
            continue
        pos = int(m["position"])
        if pos < 1 or pos > len(comps):
            return None, f"modification_position_out_of_range:{pos}"
        ccd = str(m.get("ccd") or m.get("ptmType") or "").strip().upper()
        if ccd.startswith("CCD_"):
            ccd = ccd[4:]
        if ccd:
            comps[pos - 1] = ccd
        elif str(m.get("chirality") or "").strip().upper() == "D":
            ch = seq[pos - 1]
            if ch not in _D_AA_1TO3:
                return None, f"unknown_d_amino_acid:{ch}"
            comps[pos - 1] = _D_AA_1TO3[ch]
    if chirality == "MIXED":
        has_non_l = any(gemmi.find_tabulated_residue(c).kind == gemmi.ResidueKind.AAD for c in comps)
        if not has_non_l:
            return None, "unresolved_mixed_chirality_comp_ids"
    return comps, None


def validate_member_roles(
    target_view: Mapping[str, Any],
    *,
    member_binder_chains: Sequence[str] | None,
    member_receptor_chains: Sequence[str] | None,
    allow_inherit: bool = True,
) -> dict[str, Any]:
    """Strictly verify ordered binder_chains[] / receptor_chains[] against frozen Target view (Bug #2)."""
    req_binders = [str(c).strip() for c in (target_view.get("binder_chains") or ()) if str(c).strip()]
    req_receptors = [str(c).strip() for c in (target_view.get("receptor_chains") or ()) if str(c).strip()]
    errors: list[str] = []

    if member_binder_chains is None:
        eff_binders = list(req_binders) if allow_inherit else []
    else:
        eff_binders = [str(c).strip() for c in member_binder_chains if str(c).strip()]
    if req_binders and not eff_binders:
        if member_binder_chains is None:
            errors.append(f"MISSING_BINDER_CHAIN:{req_binders}")
        else:
            errors.append("EXPLICIT_BINDER_CLEAR")
    elif req_binders and eff_binders != req_binders:
        if set(eff_binders) == set(req_binders):
            errors.append(f"BINDER_ORDER_MISMATCH:expected={req_binders},got={eff_binders}")
        elif set(eff_binders) < set(req_binders):
            missing = [c for c in req_binders if c not in eff_binders]
            errors.append(f"MISSING_BINDER_CHAIN:{missing}")
        else:
            errors.append(f"BINDER_SET_MISMATCH:expected={req_binders},got={eff_binders}")

    if member_receptor_chains is None:
        eff_receptors = list(req_receptors) if allow_inherit else []
    else:
        eff_receptors = [str(c).strip() for c in member_receptor_chains if str(c).strip()]
    if req_receptors and not eff_receptors:
        if member_receptor_chains is None:
            errors.append(f"MISSING_RECEPTOR_CHAIN:{req_receptors}")
        else:
            errors.append("EXPLICIT_RECEPTOR_CLEAR")
    elif req_receptors and eff_receptors != req_receptors:
        if set(eff_receptors) == set(req_receptors):
            errors.append(f"RECEPTOR_ORDER_MISMATCH:expected={req_receptors},got={eff_receptors}")
        else:
            errors.append(f"RECEPTOR_MISMATCH:expected={req_receptors},got={eff_receptors}")

    overlap = sorted(set(eff_binders) & set(eff_receptors))
    if overlap:
        errors.append(f"ROLE_CONFLICT_BINDER_RECEPTOR_OVERLAP:{overlap}")
    reclassified = sorted(set(req_binders) & set(eff_receptors))
    if reclassified:
        errors.append(f"ROLE_CONFLICT_BINDER_MOVED_TO_RECEPTOR:{reclassified}")

    return {
        "valid": not errors,
        "errors": errors,
        "effective_binder_chains": eff_binders,
        "effective_receptor_chains": eff_receptors,
    }


def validate_a3m_stoichiometry(
    a3m_text: str,
    expected_chains: Sequence[tuple[str, str]],
) -> dict[str, Any]:
    """Validate ColabFold `#L\\tN` / `#L1,L2\\tN1,N2` A3M stoichiometry per-segment (closes colabfold_af2_fold:467-487!)."""
    if not expected_chains:
        return {"valid": False, "errors": ["empty_expected_chains"]}
    exp_list = [(str(cid).strip(), str(seq).strip().upper()) for cid, seq in expected_chains]
    exp_lens = [len(s) for _, s in exp_list]
    exp_concat = "".join(s for _, s in exp_list)

    lines = [ln.strip() for ln in str(a3m_text or "").splitlines() if ln.strip()]
    if not lines:
        return {"valid": False, "errors": ["empty_a3m"]}

    header_lens: list[int] | None = None
    header_cards: list[int] | None = None
    start_idx = 0
    if lines[0].startswith("#"):
        m = _A3M_HEADER_RE.fullmatch(lines[0])
        if not m:
            return {"valid": False, "errors": [f"malformed_a3m_header:{lines[0]}"]}
        header_lens = [int(x) for x in m.group(1).split(",")]
        header_cards = [int(x) for x in m.group(2).split(",")]
        if len(header_lens) != len(header_cards):
            return {"valid": False, "errors": ["a3m_header_len_card_count_mismatch"]}
        if any(x <= 0 for x in header_lens) or any(x <= 0 for x in header_cards):
            return {"valid": False, "errors": ["a3m_header_non_positive_values"]}
        start_idx = 1

    # Extract query sequence (first FASTA record)
    seen_hdr = False
    q_parts: list[str] = []
    for ln in lines[start_idx:]:
        if ln.startswith(">"):
            if seen_hdr:
                break
            seen_hdr = True
            continue
        if seen_hdr:
            q_parts.append("".join(ch for ch in ln if ch.isalpha() and ch.isupper()))
    query_seq = "".join(q_parts).upper()
    if not query_seq:
        return {"valid": False, "errors": ["missing_a3m_query_sequence"]}

    errors: list[str] = []
    # Multi-chain complexes MUST declare an explicit `#L\tN` or `#L1,L2\tN1,N2` header!
    if len(exp_list) > 1 and header_lens is None:
        errors.append("missing_multimer_a3m_header")
        return {"valid": False, "errors": errors, "query_sequence": query_seq}

    if header_lens is not None and header_cards is not None:
        # Check unique-segment concatenated query length AND expanded per-copy segment lengths!
        expanded_lens: list[int] = []
        unique_seg_seqs: list[str] = []
        # In ColabFold A3M format, the query row holds the concatenation of unique segments (or all copies if cards==1).
        sum_unique = sum(header_lens)
        for seg_l, card in zip(header_lens, header_cards):
            expanded_lens.extend([seg_l] * card)

        if len(expanded_lens) != len(exp_list):
            errors.append(f"copy_count_mismatch:a3m_copies={len(expanded_lens)}!=expected={len(exp_list)}")
        else:
            # Strict per-segment length check (catches #1,3\t1,1 vs AV:ST immediately!)
            for idx, (got_l, want_l) in enumerate(zip(expanded_lens, exp_lens)):
                if got_l != want_l:
                    errors.append(f"segment_length_mismatch:seg={idx}:got={got_l}!=expected={want_l}")

        # Verify query slices match expected unique chains in exact order!
        if len(query_seq) == sum_unique:
            pos = 0
            for seg_l in header_lens:
                unique_seg_seqs.append(query_seq[pos : pos + seg_l])
                pos += seg_l
            expanded_q_seqs: list[str] = []
            for s, card in zip(unique_seg_seqs, header_cards):
                expanded_q_seqs.extend([s] * card)
            if len(expanded_q_seqs) == len(exp_list):
                for idx, (got_s, (cid, want_s)) in enumerate(zip(expanded_q_seqs, exp_list)):
                    if got_s != want_s:
                        errors.append(f"segment_sequence_mismatch:seg={idx}:chain={cid}:got={got_s}!=expected={want_s}")
        elif len(query_seq) == len(exp_concat) and all(c == 1 for c in header_cards):
            if query_seq != exp_concat:
                errors.append("concat_query_sequence_mismatch")
        else:
            errors.append(f"query_length_mismatch:len={len(query_seq)}!=header_unique_sum={sum_unique}")
    else:
        # Monomer without header
        if query_seq != exp_list[0][1]:
            errors.append(f"monomer_query_mismatch:got={query_seq}!=expected={exp_list[0][1]}")

    return {
        "valid": not errors,
        "errors": errors,
        "header_lens": header_lens,
        "header_cards": header_cards,
        "query_sequence": query_seq,
    }


def verify_target_render_readback(
    target_view: Mapping[str, Any],
    *,
    rendered_request: Mapping[str, Any] | Sequence[Any] | None,
    readback_structure_path: str | Path | None = None,
    backend: str = "af3",
) -> dict[str, Any]:
    """Verify input Target -> rendered backend request -> Gemmi readback structure (Bug #3)."""
    errors: list[str] = []
    instances = list(target_view.get("instances") or ())

    # 1. Check rendered payload preserves every target instance's ID, entity kind, AND sequence/chemistry!
    rendered_by_id: dict[str, dict[str, Any]] = {}

    def _index_seq_entries(seq_items: Sequence[Any]) -> None:
        for item in seq_items:
            if not isinstance(item, Mapping):
                continue
            for k_raw, body in item.items():
                if not isinstance(body, Mapping) or body.get("id") is None:
                    continue
                lk = str(k_raw).strip().lower()
                ids_v = body["id"]
                for x in (ids_v if isinstance(ids_v, list) else [ids_v]):
                    rendered_by_id[str(x)] = {"key": lk, "body": dict(body)}

    if isinstance(rendered_request, Mapping) and isinstance(rendered_request.get("sequences"), list):
        _index_seq_entries(rendered_request["sequences"])
    elif isinstance(rendered_request, list) and rendered_request and isinstance(rendered_request[0], Mapping):
        _index_seq_entries(rendered_request[0].get("sequences") or ())
    elif isinstance(rendered_request, Mapping) and isinstance(rendered_request.get("chains"), list):
        for ch in rendered_request["chains"]:
            if isinstance(ch, Mapping) and ch.get("chain_id"):
                rendered_by_id[str(ch["chain_id"])] = {"key": "protein", "body": dict(ch)}

    for inst in instances:
        cid = inst["chain_id"]
        if rendered_by_id:
            if cid not in rendered_by_id:
                errors.append(f"render_dropped_instance:{cid}:{inst['entity_kind']}:{inst.get('polymer_type') or inst.get('ccd_codes')}")
            else:
                rbody = rendered_by_id[cid]["body"]
                if inst["entity_kind"] == "polymer" and inst["sequence"]:
                    rseq = str(rbody.get("sequence") or "").strip().upper()
                    if rseq and rseq != inst["sequence"]:
                        errors.append(f"render_sequence_mismatch:{cid}:expected={inst['sequence']},got={rseq}")
                    elif not rseq and not rbody.get("ccdCodes"):
                        errors.append(f"render_missing_sequence:{cid}")
                elif inst["entity_kind"] == "ligand":
                    if inst["smiles"] and str(rbody.get("smiles") or rbody.get("ligand") or "") != inst["smiles"]:
                        errors.append(f"render_ligand_smiles_mismatch:{cid}")

    # 2. Check coordinate readback via Gemmi + gx_bio_entity (ambiguous selector, missing chain, closure, chirality!)
    readback_checks: list[dict[str, Any]] = []
    if readback_structure_path is not None:
        bundle = gbe.parse_structure(readback_structure_path)
        for inst in instances:
            cid = inst["chain_id"]
            if inst["entity_kind"] == "ligand":
                ligs = [
                    x for x in bundle.ligands()
                    if (x.label_asym_id == cid or x.auth_asym_id == cid)
                    and (not inst["ccd_codes"] or x.comp_id in inst["ccd_codes"])
                ]
                if len(ligs) > 1:
                    errors.append(f"readback_ambiguous_ligand_selector:{cid}:matches={len(ligs)}")
                elif not ligs:
                    errors.append(f"readback_missing_ligand:{cid}:{inst['ccd_codes'] or inst['smiles']}")
                readback_checks.append({"chain_id": cid, "entity_kind": "ligand", "present": len(ligs) == 1})
                continue

            # Never guess [0] on ambiguous bare auth_asym_id (e.g. P/Q both under auth B)!
            lbl_polys = [x for x in bundle.polymers() if x.label_asym_id == cid]
            auth_polys = [x for x in bundle.polymers() if x.auth_asym_id == cid]
            seen_k: set[str] = set()
            polys = []
            for x in lbl_polys + auth_polys:
                if x.instance_key not in seen_k:
                    seen_k.add(x.instance_key)
                    polys.append(x)
            if len(polys) > 1:
                errors.append(f"readback_ambiguous_chain_selector:{cid}:candidates={[p.label_asym_id for p in polys]}")
                readback_checks.append({"chain_id": cid, "entity_kind": "polymer", "present": False, "ambiguous": True})
                continue
            if not polys:
                errors.append(f"readback_missing_polymer:{cid}:{inst['polymer_type']}")
                readback_checks.append({"chain_id": cid, "entity_kind": "polymer", "present": False})
                continue
            poly = polys[0]
            if inst["polymer_type"] and poly.polymer_type != inst["polymer_type"]:
                errors.append(f"readback_polymer_type_mismatch:{cid}:expected={inst['polymer_type']},got={poly.polymer_type}")
            if inst["sequence"] and poly.sequence != inst["sequence"]:
                errors.append(f"readback_sequence_mismatch:{cid}:expected={inst['sequence']},got={poly.sequence}")

            # Closure check for cyclic targets (use exact gx_bio_entity verdict == 'PASS'!)
            closure_res = None
            if inst["covalent_links"]:
                chem = str(inst["covalent_links"][0].get("chemistry") or "head_to_tail_amide")
                closure_res = gbe.check_closure(bundle, poly, chemistry=chem)
                if closure_res.get("verdict") != "PASS":
                    errors.append(f"readback_closure_broken:{cid}:{chem}:{closure_res.get('verdict')}:{closure_res.get('detail')}")

            # Chirality check for ALL explicit L / D / MIXED proteins and declared comp_ids/modifications!
            chiral_res = None
            if (inst["polymer_type"] == "protein" and inst["chirality"] in ("L", "D", "MIXED")) or inst["comp_ids"] or inst["modifications"]:
                decl_comps, comp_err = _expected_comp_ids_for_instance(inst)
                if comp_err:
                    errors.append(f"readback_chirality_unresolved:{cid}:{comp_err}")
                elif decl_comps:
                    chiral_res = gbe.check_chirality(bundle, poly, declared_comp_ids=decl_comps)
                    if chiral_res.get("verdict") != "PASS":
                        errors.append(f"readback_chirality_inverted:{cid}:{chiral_res.get('verdict')}:{chiral_res.get('mismatches') or chiral_res.get('detail')}")

            readback_checks.append({
                "chain_id": cid,
                "entity_kind": "polymer",
                "present": True,
                "closure": closure_res,
                "chirality": chiral_res,
            })

    return {
        "valid": not errors,
        "backend": backend,
        "errors": errors,
        "readback_checks": readback_checks,
    }


def read_target(req: Mapping[str, Any]) -> dict[str, Any]:
    doc = json.loads(Path(req["raw_path"]).read_text(encoding="utf-8"))
    if not isinstance(doc, Mapping):
        raise ValueError("bio.target/1 raw input must be a JSON object")
    view = build_target_view(doc, raw_ref=str(req["raw_ref"]))
    params = dict(req.get("params") or {})
    if "validate_member" in params and isinstance(params["validate_member"], Mapping):
        vm = params["validate_member"]
        view["member_role_check"] = validate_member_roles(
            view,
            member_binder_chains=vm.get("binder_chains"),
            member_receptor_chains=vm.get("receptor_chains"),
            allow_inherit=bool(vm.get("allow_inherit", True)),
        )
    if "a3m_text" in params:
        exp_chains = [(r["chain_id"], r["sequence"]) for r in view["instances"] if r["entity_kind"] == "polymer"]
        view["a3m_stoichiometry_check"] = validate_a3m_stoichiometry(str(params["a3m_text"]), exp_chains)
    return view


# ---------------------------------------------------------------- View 3: Features (bio.features/1) — Bug #4


def build_features_view(
    data_json: Mapping[str, Any],
    *,
    raw_ref: str,
    strategy_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Index full AF3 search `data.json` into per-instance `bio.features/1` (refuses Path & duplicate IDs)."""
    idx = gbe.index_af3_search(data_json)
    smeta = dict(strategy_meta or {})
    strategy = str(smeta.get("strategy") or "af3_data_pipeline")
    code_ver = str(smeta.get("code_version") or "af3")
    db_snap = str(smeta.get("db_snapshot") or "local_offline")
    cutoff = str(smeta.get("cutoff_date") or "unspecified")

    by_chain: dict[str, dict[str, Any]] = {}
    for cid, rec in sorted(idx["by_chain"].items()):
        q_sha = hashlib.sha256(rec["sequence"].encode("utf-8")).hexdigest()
        t_list = []
        for t in rec["templates"]:
            if not isinstance(t, Mapping):
                continue
            mmcif_txt = str(t.get("mmcif") or "")
            t_list.append(
                {
                    "mmcif_sha256": hashlib.sha256(mmcif_txt.encode("utf-8")).hexdigest() if mmcif_txt else None,
                    "mmcif_path": t.get("mmcifPath"),
                    "query_indices": list(t.get("queryIndices") or ()),
                    "template_indices": list(t.get("templateIndices") or ()),
                    "mmcif": mmcif_txt,
                }
            )
        skey = _canon_sha256(
            {
                "polymer_type": rec["polymer_type"],
                "query_sha256": q_sha,
                "paired_group": rec["paired_group"],
                "copies": rec["copies"],
                "strategy": strategy,
                "code_version": code_ver,
                "db_snapshot": db_snap,
                "cutoff_date": cutoff,
            }
        )
        by_chain[cid] = {
            "chain_id": cid,
            "polymer_type": rec["polymer_type"],
            "sequence": rec["sequence"],
            "query_sha256": q_sha,
            "copies": rec["copies"],
            "paired_group": list(rec["paired_group"]),
            "query_matches_sequence": rec["query_matches_sequence"],
            "unpaired_msa": {
                "status": rec["unpaired_status"],
                "depth": rec["unpaired_depth"],
                "sha256": rec["unpaired_sha256"],
                "raw": rec["unpairedMsa"],
            },
            "paired_msa": {
                "status": rec["paired_status"],
                "depth": rec["paired_depth"],
                "sha256": rec["paired_sha256"],
                "raw": rec["pairedMsa"],
            },
            "templates": t_list,
            "template_count": len(t_list),
            "templates_content_sha256": rec["templates_content_sha256"],
            "search_key": skey,
        }

    known = {
        "schema": "gx.bio.features/1",
        "object_type": "bio.features/1",
        "raw_ref": raw_ref,
        "source_format": "af3_data_json",
        "strategy_meta": {"strategy": strategy, "code_version": code_ver, "db_snapshot": db_snap, "cutoff_date": cutoff},
        "by_chain": by_chain,
        "chain_ids": sorted(by_chain),
    }
    return _preserve_unknown(data_json, known)


def match_features_for_target(
    target_view: Mapping[str, Any],
    features_view: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Match per-instance features against a Target view with strict polymer_type, query_sha256 & paired-group rules."""
    instances = list(target_view.get("instances") or ())
    by_chain = dict((features_view or {}).get("by_chain") or {})
    by_seq: dict[str, list[dict[str, Any]]] = {}
    for rec in by_chain.values():
        by_seq.setdefault(rec["sequence"], []).append(rec)

    # Full target polymer group signature for paired MSA compatibility check
    target_poly_sigs = [
        (r["polymer_type"], r["sequence"]) for r in instances if r["entity_kind"] == "polymer"
    ]
    feat_poly_sigs = [
        (by_chain[cid]["polymer_type"], by_chain[cid]["sequence"]) for cid in sorted(by_chain)
    ]
    paired_group_exact = bool(by_chain) and (target_poly_sigs == feat_poly_sigs)

    matched: dict[str, dict[str, Any]] = {}
    issues: list[str] = []

    for inst in instances:
        iid = inst["instance_id"]
        cid = inst["chain_id"]
        src_cid = inst.get("source_chain_id") or cid
        if inst["entity_kind"] != "polymer":
            matched[iid] = {"status": "not_applicable", "chain_id": cid, "feature": None}
            continue
        seq = inst["sequence"]
        q_sha = hashlib.sha256(seq.encode("utf-8")).hexdigest()
        cand = by_chain.get(cid) or by_chain.get(src_cid)
        match_mode = "exact_chain_id" if cid in by_chain else ("source_chain_id" if src_cid in by_chain else "none")

        if cand is not None:
            if cand["polymer_type"] != inst["polymer_type"]:
                issues.append(f"polymer_type_mismatch:{cid}:feat={cand['polymer_type']}!=target={inst['polymer_type']}")
                matched[iid] = {"status": "mismatch", "match_mode": "polymer_type_mismatch", "chain_id": cid, "feature": None}
                continue
            if cand["query_sha256"] != q_sha:
                issues.append(f"query_sha256_mismatch:{cid}")
                matched[iid] = {"status": "mismatch", "match_mode": "query_sha256_mismatch", "chain_id": cid, "feature": None}
                continue
            if not cand["query_matches_sequence"]:
                issues.append(f"a3m_query_mismatch:{cid}")
                matched[iid] = {"status": "mismatch", "match_mode": "a3m_query_mismatch", "chain_id": cid, "feature": None}
                continue
        else:
            # Unambiguous single-chain sequence fallback ONLY when all same-sequence entries share identical features!
            seq_cands = [c for c in by_seq.get(seq, ()) if c["query_matches_sequence"] and c["polymer_type"] == inst["polymer_type"]]
            fps = {
                (c["unpaired_msa"]["sha256"], c["paired_msa"]["sha256"], c["templates_content_sha256"])
                for c in seq_cands
            }
            if len(fps) > 1:
                issues.append(f"ambiguous_same_sequence_different_features:{cid}")
                matched[iid] = {"status": "ambiguous", "match_mode": "ambiguous_same_sequence_different_features", "chain_id": cid, "feature": None}
                continue
            if len(fps) == 1:
                cand = seq_cands[0]
                match_mode = "unambiguous_sequence_fallback"

        if cand is None:
            matched[iid] = {"status": "not_provided", "match_mode": "none", "chain_id": cid, "feature": None}
            continue

        # Single-chain unpaired MSA is reusable whenever query_sha256 matches; paired MSA requires full group match!
        eff_feat = dict(cand)
        if not paired_group_exact and cand["paired_msa"]["status"] in ("hits", "query_only"):
            eff_feat["paired_msa"] = {
                "status": "not_reusable_group_changed",
                "depth": 0,
                "sha256": None,
                "raw": "",
            }
        matched[iid] = {
            "status": "matched",
            "match_mode": match_mode,
            "chain_id": cid,
            "paired_reusable": paired_group_exact,
            "feature": eff_feat,
        }

    return {
        "matched_by_instance": matched,
        "paired_group_exact": paired_group_exact,
        "issues": issues,
        "all_clean": not issues,
    }


def read_features(req: Mapping[str, Any]) -> dict[str, Any]:
    raw_path = Path(req["raw_path"])
    raw_text = raw_path.read_text(encoding="utf-8")
    # Refuse bare top-level unpaired_msa.a3m masquerading as multi-chain bio.features/1!
    stripped = raw_text.lstrip()
    if stripped.startswith((">", "#")):
        raise ValueError(
            "bio.features/1 requires complete AF3 search data.json Mapping, "
            "NOT bare top-level unpaired_msa.a3m (which only carries chain 1)"
        )
    doc = json.loads(raw_text)
    if not isinstance(doc, Mapping):
        raise TypeError(f"bio.features/1 requires decoded JSON object, got {type(doc).__name__}")
    # Same-major round-trip of already-normalized gx.bio.features/1 preserves by_chain & unknown fields losslessly!
    if doc.get("schema") == "gx.bio.features/1" and isinstance(doc.get("by_chain"), Mapping):
        by_chain = dict(doc["by_chain"])
        known = {
            "schema": "gx.bio.features/1",
            "object_type": "bio.features/1",
            "raw_ref": str(req["raw_ref"]),
            "source_format": str(doc.get("source_format") or "bio_features_v1"),
            "strategy_meta": dict(doc.get("strategy_meta") or {}),
            "by_chain": by_chain,
            "chain_ids": sorted(by_chain),
        }
        out = _preserve_unknown(doc, known)
        if isinstance(doc.get("unknown_fields"), Mapping):
            merged_ext = dict(doc["unknown_fields"])
            merged_ext.update(out.get("unknown_fields") or {})
            merged_ext.pop("unknown_fields", None)
            if merged_ext:
                out["unknown_fields"] = merged_ext
        return out
    params = dict(req.get("params") or {})
    return build_features_view(
        doc,
        raw_ref=str(req["raw_ref"]),
        strategy_meta=params.get("strategy_meta") if isinstance(params.get("strategy_meta"), Mapping) else None,
    )
