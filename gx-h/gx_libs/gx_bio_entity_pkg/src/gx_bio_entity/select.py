"""Single-pass TargetSpec & bound-entity selection, collision-free output chain IDs,
and tri-state chemical identity reconciliation (confirmed / unverified / contradicted).

All downstream consumers (interface geometry, AF3/Protenix projection, bio-verifier)
read the exact same immutable BoundSelection without re-parsing or guessing chains.
"""
from __future__ import annotations

import pickle
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import gemmi

from .bundle import EntityBundle, MolecularInstance

_GENERIC_LIGAND_COMPS = frozenset({"UNL", "LIG", "UNK", "DRG", "MOL", "INH", "SUB", "HET"})
_LIGAND_KINDS = frozenset({"ligand", "small_molecule", "non_polymer", "ion", "cofactor", "ccd", "smiles"})
_CHAIN_ALPHABET = [chr(c) for c in range(ord("A"), ord("Z") + 1)] + [
    f"{chr(a)}{chr(b)}"
    for a in range(ord("A"), ord("Z") + 1)
    for b in range(ord("A"), ord("Z") + 1)
]
_DNA_COMPLEMENT = str.maketrans("ACGTUNacgtun", "TGCAANtgcaan")


def revcomp_dna(seq: str) -> str:
    return str(seq or "").strip().translate(_DNA_COMPLEMENT)[::-1].upper()


def _norm_mol_type(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val in ("protein", "polypeptide", "peptide", "cyclic_peptide", "macrocycle", "peptide_l", "peptide_d"):
        return "protein"
    if val in ("rna", "polyribonucleotide"):
        return "rna"
    if val in ("dna", "polydeoxyribonucleotide"):
        return "dna"
    if val in _LIGAND_KINDS:
        return "ligand"
    return val or "unknown"


def _normalize_ccd_codes(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = [p.strip().upper() for p in re.split(r"[,;\s]+", raw) if p.strip()]
        return [p[4:] if p.startswith("CCD_") else p for p in parts]
    if isinstance(raw, (list, tuple)):
        out: list[str] = []
        for item in raw:
            out.extend(_normalize_ccd_codes(item))
        return out
    return []


_SMILES_TOKEN_RE = re.compile(
    r"\[([^\]]+)\]|(Cl|Br|Si|Se|Na|Mg|Ca|Zn|Fe|Mn|Cu|Co|Ni|Mo|Li|Al|As|Hg|Pb|Sn|Pt|Au|Ag|Cd|Cs|Ba|Sr|Rb|[BCNOPSFIbcnopsfi])"
)


def smiles_heavy_element_counts(smiles: str) -> dict[str, int] | None:
    """Count heavy-atom elements directly from a SMILES string (pure stdlib fallback)."""
    s = str(smiles or "").strip()
    if not s:
        return None
    counts: dict[str, int] = {}
    for m in _SMILES_TOKEN_RE.finditer(s):
        bracket, organic = m.group(1), m.group(2)
        if bracket is not None:
            el_m = re.match(r"^\d*([A-Z][a-z]?|[bcnops])", bracket)
            if not el_m:
                continue
            el = el_m.group(1)
            el = el[0].upper() + (el[1:].lower() if len(el) > 1 else "")
        else:
            el = organic[0].upper() + (organic[1:].lower() if len(organic) > 1 else "")
        if el.upper() in ("H", "D", "T"):
            continue
        key = el.upper()
        counts[key] = counts.get(key, 0) + 1
    return counts if counts else None


def _canonicalize_smiles_optional(smiles: str) -> str | None:
    """Return RDKit canonical isomeric/non-isomeric SMILES if RDKit is installed, else None."""
    try:
        from rdkit import Chem  # type: ignore[import-not-found]
        mol = Chem.MolFromSmiles(smiles)
        if mol is None:
            return None
        return Chem.MolToSmiles(mol, isomericSmiles=False, canonical=True)
    except Exception:
        return None


class LocalCCDLookup:
    """Deterministic local CCD identity lookup backed by site-mounted Boltz ccd.pkl or Gemmi CCD."""

    def __init__(self, ccd_pkl_path: str | Path | None = None):
        self._pkl_path = Path(ccd_pkl_path) if ccd_pkl_path else None
        self._pkl_cache: Mapping[str, Any] | None = None
        self._pkl_loaded = False

    def _load_pkl(self) -> Mapping[str, Any]:
        if self._pkl_loaded:
            return self._pkl_cache or {}
        self._pkl_loaded = True
        if self._pkl_path is not None and self._pkl_path.is_file():
            try:
                with self._pkl_path.open("rb") as fh:
                    obj = pickle.load(fh)
                if isinstance(obj, Mapping):
                    self._pkl_cache = obj
            except Exception:
                self._pkl_cache = {}
        return self._pkl_cache or {}

    def entry_info(self, comp_id: str) -> dict[str, Any] | None:
        code = str(comp_id or "").strip().upper()
        if not code:
            return None
        pkl = self._load_pkl()
        mol = pkl.get(code)
        if mol is not None:
            info: dict[str, Any] = {"comp_id": code, "source": "local_ccd_pkl"}
            # Boltz ccd.pkl stores RDKit Mol objects when rdkit is installed, or dicts
            if isinstance(mol, Mapping):
                if mol.get("smiles"):
                    info["smiles"] = str(mol["smiles"])
                if mol.get("formula"):
                    info["element_counts"] = dict(mol["formula"])
                return info
            try:
                from rdkit import Chem  # type: ignore[import-not-found]
                no_h = Chem.RemoveHs(mol)
                info["smiles"] = Chem.MolToSmiles(no_h, isomericSmiles=False, canonical=True)
                el_counts: dict[str, int] = {}
                for atom in no_h.GetAtoms():
                    sym = atom.GetSymbol().upper()
                    if sym not in ("H", "D", "T"):
                        el_counts[sym] = el_counts.get(sym, 0) + 1
                info["element_counts"] = el_counts
                return info
            except Exception:
                pass
        # Gemmi built-in monomer/CCD table fallback (pure Gemmi 0.7.5, works without RDKit!)
        res_info = gemmi.find_tabulated_residue(code)
        if res_info.found():
            return {"comp_id": code, "source": "gemmi_tabulated"}
        return None


# Minimal well-known canonical heavy-atom formulas & SMILES for common site cofactors/ligands
# when RDKit / ccd.pkl is not installed in a slim CPU environment.
_KNOWN_CCD_CANONICAL: dict[str, tuple[dict[str, int], tuple[str, ...]]] = {
    "GOL": ({"C": 3, "O": 3}, ("OCC(O)CO", "C(C(CO)O)O")),
    "ATP": (
        {"C": 10, "N": 5, "O": 13, "P": 3},
        (
            "Nc1ncnc2c1ncn2[C@@H]1O[C@H](COP(=O)(O)OP(=O)(O)OP(=O)(O)O)[C@@H](O)[C@H]1O",
            "Nc1ncnc2c1ncn2C1OC(COP(=O)(O)OP(=O)(O)OP(=O)(O)O)C(O)C1O",
        ),
    ),
    "ADP": ({"C": 10, "N": 5, "O": 10, "P": 2}, ()),
    "AMP": ({"C": 10, "N": 5, "O": 7, "P": 1}, ()),
    "GTP": ({"C": 10, "N": 5, "O": 14, "P": 3}, ()),
    "MG": ({"MG": 1}, ("[Mg+2]", "[Mg]")),
    "ZN": ({"ZN": 1}, ("[Zn+2]", "[Zn]")),
}


def reconcile_entity_identity(
    instance: MolecularInstance | None,
    *,
    declared_kind: str,
    declared_polymer_type: str | None = None,
    declared_sequence: str | None = None,
    declared_ccd_codes: Sequence[str] = (),
    declared_smiles: str | None = None,
    ccd_lookup: LocalCCDLookup | None = None,
) -> dict[str, Any]:
    """Tri-state identity reconciliation: status in ('confirmed', 'unverified', 'contradicted')."""
    if instance is None:
        return {
            "status": "contradicted",
            "confirmed": False,
            "coordinate_present": False,
            "coordinate_mismatch": True,
            "identity_unverified": False,
            "detail": "missing_coordinates",
        }
    if instance.non_finite_atom_count > 0:
        return {
            "status": "contradicted",
            "confirmed": False,
            "coordinate_present": True,
            "coordinate_mismatch": True,
            "identity_unverified": False,
            "detail": f"non_finite_atoms:{instance.non_finite_atom_count}",
        }

    ekind = "ligand" if _norm_mol_type(declared_kind) == "ligand" else "polymer"
    if ekind != instance.entity_kind:
        return {
            "status": "contradicted",
            "confirmed": False,
            "coordinate_present": True,
            "coordinate_mismatch": True,
            "identity_unverified": False,
            "detail": f"entity_kind_conflict:declared={ekind},observed={instance.entity_kind}",
        }

    if ekind == "polymer":
        want_pt = _norm_mol_type(declared_polymer_type) if declared_polymer_type else instance.polymer_type
        if want_pt not in ("unknown", None) and instance.polymer_type not in ("unknown", None) and want_pt != instance.polymer_type:
            return {
                "status": "contradicted",
                "confirmed": False,
                "coordinate_present": True,
                "coordinate_mismatch": True,
                "identity_unverified": False,
                "detail": f"polymer_type_conflict:declared={want_pt},observed={instance.polymer_type}",
            }
        if declared_sequence:
            want_seq = str(declared_sequence).strip().upper()
            obs_seq = instance.sequence.upper()
            if len(want_seq) != len(obs_seq):
                return {
                    "status": "contradicted",
                    "confirmed": False,
                    "coordinate_present": True,
                    "coordinate_mismatch": True,
                    "identity_unverified": False,
                    "conserved": False,
                    "mutation_count": abs(len(want_seq) - len(obs_seq)),
                    "detail": f"sequence_length_mismatch:declared={len(want_seq)},observed={len(obs_seq)}",
                }
            muts = sum(1 for a, b in zip(want_seq, obs_seq) if a != b)
            if muts > 0:
                return {
                    "status": "contradicted",
                    "confirmed": False,
                    "coordinate_present": True,
                    "coordinate_mismatch": True,
                    "identity_unverified": False,
                    "conserved": False,
                    "mutation_count": muts,
                    "detail": f"sequence_mismatch:mutations={muts}",
                }
            return {
                "status": "confirmed",
                "confirmed": True,
                "coordinate_present": True,
                "coordinate_mismatch": False,
                "identity_unverified": False,
                "conserved": True,
                "mutation_count": 0,
                "detail": None,
            }
        return {
            "status": "confirmed",
            "confirmed": True,
            "coordinate_present": True,
            "coordinate_mismatch": False,
            "identity_unverified": False,
            "conserved": True,
            "mutation_count": 0,
            "detail": None,
        }

    # Ligand identity reconciliation
    obs_comp = instance.comp_id.upper()
    ccds = _normalize_ccd_codes(declared_ccd_codes)
    smiles = str(declared_smiles or "").strip()

    if ccds:
        if obs_comp in ccds:
            return {
                "status": "confirmed",
                "confirmed": True,
                "coordinate_present": True,
                "coordinate_mismatch": False,
                "identity_unverified": False,
                "detail": None,
            }
        if obs_comp in _GENERIC_LIGAND_COMPS:
            return {
                "status": "unverified",
                "confirmed": False,
                "coordinate_present": True,
                "coordinate_mismatch": False,
                "identity_unverified": True,
                "detail": f"generic_comp_cannot_confirm_ccd:observed={obs_comp},declared={ccds[0]}",
            }
        return {
            "status": "contradicted",
            "confirmed": False,
            "coordinate_present": True,
            "coordinate_mismatch": True,
            "identity_unverified": False,
            "detail": f"ligand_ccd_mismatch:declared={ccds[0]},observed={obs_comp}",
        }

    if smiles:
        obs_formula = instance.element_formula_dict()
        want_formula = smiles_heavy_element_counts(smiles)
        # First check hard elemental formula contradiction when observed ligand has real heavy atoms
        if obs_formula and want_formula and obs_comp not in _GENERIC_LIGAND_COMPS and obs_formula != want_formula:
            return {
                "status": "contradicted",
                "confirmed": False,
                "coordinate_present": True,
                "coordinate_mismatch": True,
                "identity_unverified": False,
                "detail": f"ligand_formula_mismatch:observed={obs_comp}{obs_formula},declared_smiles={want_formula}",
            }
        # Local CCD lookup proof (RDKit canonical SMILES via ccd.pkl or known canonical SMILES)
        if obs_comp not in _GENERIC_LIGAND_COMPS:
            ccd_info = ccd_lookup.entry_info(obs_comp) if ccd_lookup else None
            if ccd_info and ccd_info.get("smiles"):
                c_want = _canonicalize_smiles_optional(smiles) or smiles
                c_obs = _canonicalize_smiles_optional(ccd_info["smiles"]) or ccd_info["smiles"]
                if c_want == c_obs:
                    return {
                        "status": "confirmed",
                        "confirmed": True,
                        "coordinate_present": True,
                        "coordinate_mismatch": False,
                        "identity_unverified": False,
                        "detail": None,
                    }
                if ccd_info.get("element_counts") and want_formula and ccd_info["element_counts"] != want_formula:
                    return {
                        "status": "contradicted",
                        "confirmed": False,
                        "coordinate_present": True,
                        "coordinate_mismatch": True,
                        "identity_unverified": False,
                        "detail": f"ligand_ccd_smiles_conflict:observed={obs_comp}",
                    }
            known = _KNOWN_CCD_CANONICAL.get(obs_comp)
            if known is not None:
                k_formula, k_smiles = known
                c_want = _canonicalize_smiles_optional(smiles) or smiles
                k_canon = {_canonicalize_smiles_optional(ks) or ks for ks in k_smiles}
                if c_want in k_canon or smiles in k_smiles:
                    if not obs_formula or obs_formula == k_formula:
                        return {
                            "status": "confirmed",
                            "confirmed": True,
                            "coordinate_present": True,
                            "coordinate_mismatch": False,
                            "identity_unverified": False,
                            "detail": None,
                        }
                elif want_formula and want_formula != k_formula:
                    return {
                        "status": "contradicted",
                        "confirmed": False,
                        "coordinate_present": True,
                        "coordinate_mismatch": True,
                        "identity_unverified": False,
                        "detail": f"ligand_formula_mismatch:observed={obs_comp}{k_formula},declared={want_formula}",
                    }
        # Generic UNL + SMILES or non-contradicted SMILES without graph equivalence proof -> unverified (NOT contradicted!)
        return {
            "status": "unverified",
            "confirmed": False,
            "coordinate_present": True,
            "coordinate_mismatch": False,
            "identity_unverified": True,
            "detail": f"smiles_equivalence_unverified:observed={obs_comp}",
        }

    # Neither CCD nor SMILES declared: confirm if non-generic comp_id present
    if obs_comp in _GENERIC_LIGAND_COMPS:
        return {
            "status": "unverified",
            "confirmed": False,
            "coordinate_present": True,
            "coordinate_mismatch": False,
            "identity_unverified": True,
            "detail": f"generic_ligand_without_smiles:{obs_comp}",
        }
    return {
        "status": "confirmed",
        "confirmed": True,
        "coordinate_present": True,
        "coordinate_mismatch": False,
        "identity_unverified": False,
        "detail": None,
    }


@dataclass(frozen=True)
class BoundEntity:
    """One selected target or binder entity linking declaration, MolecularInstance, output chain ID, and identity verdict."""

    output_chain_id: str
    role: str  # "binder" | "receptor"
    entity_kind: str  # "polymer" | "ligand" | "missing"
    polymer_type: str | None  # "protein" | "rna" | "dna" | None
    sequence: str
    ccd_codes: tuple[str, ...]
    smiles: str
    source_auth_asym_id: str
    source_label_asym_id: str
    instance: MolecularInstance | None
    identity_status: str  # "confirmed" | "unverified" | "contradicted"
    identity_detail: str | None
    conserved: bool | None = None
    mutation_count: int | None = None
    auto_generated_complement: bool = False

    def to_manifest_dict(self) -> dict[str, Any]:
        return {
            "chain_id": self.output_chain_id,
            "coord_chain_id": self.instance.auth_asym_id if self.instance else self.source_auth_asym_id,
            "source_chain_id": self.source_auth_asym_id or self.output_chain_id,
            **({"source_label_asym_id": self.source_label_asym_id} if self.source_label_asym_id else {}),
            **({"instance_key": self.instance.instance_key} if self.instance else {}),
            "role": self.role,
            "entity_kind": self.entity_kind,
            "polymer_type": self.polymer_type or self.entity_kind,
            "sequence": self.sequence,
            "length": len(self.sequence) if self.entity_kind == "polymer" else (1 if self.entity_kind == "ligand" else 0),
            **({"ccd_codes": list(self.ccd_codes)} if self.ccd_codes else {}),
            **({"smiles": self.smiles} if self.smiles else {}),
            "coordinate_present": self.instance is not None,
            "coordinate_mismatch": self.identity_status == "contradicted",
            "identity_unverified": self.identity_status == "unverified",
            "identity_status": self.identity_status,
            **({"mismatch_detail": self.identity_detail} if self.identity_status == "contradicted" and self.identity_detail else {}),
            **({"unverified_detail": self.identity_detail} if self.identity_status == "unverified" and self.identity_detail else {}),
            **({"observed_polymer_type": self.instance.polymer_type} if self.instance and self.instance.polymer_type else {}),
            **({"observed_comp_ids": [self.instance.comp_id]} if self.instance and self.instance.comp_id else {}),
            **({"conserved": self.conserved} if self.conserved is not None else {}),
            **({"mutation_count": self.mutation_count} if self.mutation_count is not None else {}),
            **({"auto_generated_complement": True} if self.auto_generated_complement else {}),
        }


@dataclass(frozen=True)
class BoundSelection:
    """Single immutable entity selection consumed identically by geometry, serializers, and verifier."""

    bundle: EntityBundle
    entities: tuple[BoundEntity, ...]
    target_chain_map: Mapping[str, str]
    target_subchain_map: Mapping[str, str]
    unresolved_reasons: tuple[str, ...]

    def binders(self) -> list[BoundEntity]:
        return [e for e in self.entities if e.role == "binder"]

    def receptors(self) -> list[BoundEntity]:
        return [e for e in self.entities if e.role == "receptor"]

    def manifest_list(self) -> list[dict[str, Any]]:
        return [e.to_manifest_dict() for e in self.entities]


def _pick_unused_chain_id(used: set[str], preferred: str | None = None) -> str:
    if preferred and preferred not in used:
        used.add(preferred)
        return preferred
    for cid in _CHAIN_ALPHABET:
        if cid not in used:
            used.add(cid)
            return cid
    raise ValueError("Exhausted available chain identifiers")


def _match_instance(
    bundle: EntityBundle,
    *,
    auth_chain: str = "",
    label_asym_id: str = "",
    entity_kind: str = "",
    comp_id: str = "",
    seq_num: int | None = None,
    used_keys: set[str],
) -> tuple[MolecularInstance | None, str | None]:
    """Select one exact MolecularInstance without merging subchains or ligands."""
    want_kind = "ligand" if _norm_mol_type(entity_kind) == "ligand" else ("polymer" if entity_kind else "")
    want_comp = str(comp_id or "").strip().upper()
    lbl = str(label_asym_id or "").strip()
    auth = str(auth_chain or "").strip()

    if lbl:
        cands = [i for i in bundle.instances if i.label_asym_id == lbl and i.instance_key not in used_keys]
        if auth:
            auth_cands = [i for i in cands if i.auth_asym_id == auth]
            if auth_cands:
                cands = auth_cands
        if want_kind:
            cands = [i for i in cands if i.entity_kind == want_kind]
        if want_comp:
            cands = [i for i in cands if i.comp_id == want_comp]
        if seq_num is not None:
            cands = [i for i in cands if i.seq_num == seq_num]
        if not cands:
            return None, f"unresolved_target_label:{lbl}"
        return cands[0], None

    cands = [i for i in bundle.instances if i.instance_key not in used_keys]
    if auth:
        cands = [i for i in cands if i.auth_asym_id == auth]
    if want_kind:
        cands = [i for i in cands if i.entity_kind == want_kind]
    if want_comp:
        comp_matches = [i for i in cands if i.comp_id == want_comp]
        if comp_matches:
            cands = comp_matches
    if seq_num is not None:
        seq_matches = [i for i in cands if i.seq_num == seq_num]
        if seq_matches:
            cands = seq_matches
    if not cands:
        desc = auth or want_comp or want_kind or "entity"
        return None, f"unresolved_target_entity:{desc}"
    return cands[0], None


def _specs_from_target_spec(target_spec: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Extract ordered entity declarations from frozen gx.target_spec/1|2."""
    out: list[dict[str, Any]] = []
    entities = target_spec.get("entities")
    if isinstance(entities, list) and entities:
        for ent in entities:
            if not isinstance(ent, Mapping):
                continue
            role_raw = str(ent.get("role") or "receptor").strip().lower()
            role = "binder" if role_raw in ("binder", "design", "designed", "aptamer", "candidate") else "receptor"
            mol = _norm_mol_type(ent.get("molecule") or ent.get("polymer_type") or ent.get("entity_kind"))
            ekind = "ligand" if mol == "ligand" else "polymer"
            out.append({
                "role": role,
                "entity_kind": ekind,
                "polymer_type": None if ekind == "ligand" else (mol if mol != "unknown" else None),
                "chain_id": str(ent.get("chain") or ent.get("auth_asym_id") or ent.get("chain_id") or "").strip(),
                "label_asym_id": str(ent.get("label_asym_id") or ent.get("subchain_id") or "").strip(),
                "ccd_codes": _normalize_ccd_codes(ent.get("ccd_codes") if ent.get("ccd_codes") is not None else (ent.get("ccd") or ent.get("comp_id"))),
                "smiles": str(ent.get("smiles") or "").strip(),
                "sequence": str(ent.get("sequence") or "").strip().upper(),
                "res_seq": int(ent["res_seq"]) if ent.get("res_seq") is not None else None,
            })
        return out
    # Legacy single/multi target_chain_id fallback
    chains = target_spec.get("target_chains") or target_spec.get("target_chain_id") or target_spec.get("target_chain")
    if isinstance(chains, str):
        chains = [c.strip() for c in chains.split(",") if c.strip()]
    if isinstance(chains, (list, tuple)):
        for c in chains:
            if str(c).strip():
                out.append({"role": "receptor", "entity_kind": "", "chain_id": str(c).strip()})
    return out


def select_bound_entities(
    bundle: EntityBundle,
    *,
    target_spec: Mapping[str, Any] | None = None,
    target_chains: Sequence[str] = (),
    binder_chains: Sequence[str] = (),
    required_entities: Sequence[Mapping[str, Any]] | None = None,
    ccd_lookup: LocalCCDLookup | None = None,
    expand_dna_complement: bool = False,
) -> BoundSelection:
    """Bind declarations to exact MolecularInstances with collision-free output chain IDs.

    Guarantees:
      - Bystander ligands / waters never enter BoundSelection.
      - Explicit label_asym_id mismatches fail explicitly without silent author-chain fallback.
      - Co-chain ligands (ATP + GOL) and sibling subchains (P + Q) remain distinct instances.
      - Original kept polymer auth_asym_ids are reserved before assigning fresh IDs to split instances.
    """
    specs: list[dict[str, Any]] = []
    if required_entities is not None:
        for req in required_entities:
            ek = "ligand" if _norm_mol_type(req.get("entity_kind") or req.get("polymer_type")) == "ligand" else "polymer"
            pt = None if ek == "ligand" else _norm_mol_type(req.get("polymer_type"))
            if pt == "unknown":
                pt = None
            specs.append({
                "role": str(req.get("role") or "receptor").strip().lower(),
                "entity_kind": ek,
                "polymer_type": pt,
                "chain_id": str(req.get("coord_chain_id") or req.get("chain_id") or "").strip(),
                "preferred_out_id": str(req.get("chain_id") or "").strip(),
                "source_chain_id": str(req.get("source_chain_id") or req.get("chain_id") or "").strip(),
                "label_asym_id": str(req.get("label_asym_id") or req.get("source_label_asym_id") or "").strip(),
                "ccd_codes": _normalize_ccd_codes(req.get("ccd_codes") if req.get("ccd_codes") is not None else (req.get("ccd") or req.get("comp_id"))),
                "smiles": str(req.get("smiles") or "").strip(),
                "sequence": str(req.get("sequence") or "").strip().upper(),
                "res_seq": int(req["res_seq"]) if req.get("res_seq") is not None else None,
                "auto_generated_complement": bool(req.get("auto_generated_complement")),
            })
    else:
        for bc in binder_chains:
            c = str(bc).strip()
            if c:
                specs.append({"role": "binder", "entity_kind": "", "chain_id": c, "source_chain_id": c})
        if target_spec:
            specs.extend(_specs_from_target_spec(target_spec))
        elif target_chains:
            for tc in target_chains:
                c = str(tc).strip()
                if c:
                    # Legacy chain-only calls select ALL non-water instances on explicitly bound chain
                    # (polymer + explicitly present ligands on that chain, keeping each distinct!)
                    matching = [i for i in bundle.instances if i.auth_asym_id == c]
                    if not matching:
                        specs.append({"role": "receptor", "entity_kind": "", "chain_id": c, "source_chain_id": c})
                    else:
                        for inst in matching:
                            specs.append({
                                "role": "receptor",
                                "entity_kind": inst.entity_kind,
                                "polymer_type": inst.polymer_type,
                                "chain_id": inst.auth_asym_id,
                                "source_chain_id": inst.auth_asym_id,
                                "label_asym_id": inst.label_asym_id,
                                "ccd_codes": [inst.comp_id] if inst.entity_kind == "ligand" else [],
                                "res_seq": inst.seq_num,
                            })
        else:
            # Default: all non-binder polymer subchains only (NEVER drag in unbound bystander ligands
            # or double-bind an explicitly declared binder chain on a monomer!).
            # Only when the structure contains NO polymers at all and no binder_chains were passed
            # (pure ligand coordinate file, e.g. an authentic ATP reference), bind its non-water ligands.
            binder_set = {str(bc).strip() for bc in binder_chains if str(bc).strip()}
            polys = [p for p in bundle.polymers() if p.auth_asym_id not in binder_set]
            if polys:
                for inst in polys:
                    specs.append({
                        "role": "receptor",
                        "entity_kind": "polymer",
                        "polymer_type": inst.polymer_type,
                        "chain_id": inst.auth_asym_id,
                        "source_chain_id": inst.auth_asym_id,
                        "label_asym_id": inst.label_asym_id,
                    })
            elif not binder_set:
                for inst in bundle.ligands():
                    specs.append({
                        "role": "receptor",
                        "entity_kind": "ligand",
                        "polymer_type": None,
                        "chain_id": inst.auth_asym_id,
                        "source_chain_id": inst.auth_asym_id,
                        "label_asym_id": inst.label_asym_id,
                        "ccd_codes": [inst.comp_id],
                        "res_seq": inst.seq_num,
                    })

    used_keys: set[str] = set()
    matched_rows: list[tuple[dict[str, Any], MolecularInstance | None, str | None]] = []
    unresolved: list[str] = []

    for spec in specs:
        want_comp = (spec.get("ccd_codes") or [""])[0]
        inst, err = _match_instance(
            bundle,
            auth_chain=spec.get("chain_id", ""),
            label_asym_id=spec.get("label_asym_id", ""),
            entity_kind=spec.get("entity_kind", ""),
            comp_id=want_comp,
            seq_num=spec.get("res_seq"),
            used_keys=used_keys,
        )
        if inst is not None:
            used_keys.add(inst.instance_key)
        elif err:
            unresolved.append(err)
        matched_rows.append((spec, inst, err))

    # Reserve ALL kept original polymer auth_asym_ids FIRST so co-chain ligands never steal a real protein chain ID!
    reserved_ids: set[str] = set()
    for spec, inst, _ in matched_rows:
        ek = spec.get("entity_kind") or (inst.entity_kind if inst else "")
        if ek == "polymer":
            pref = spec.get("preferred_out_id") or (inst.auth_asym_id if inst else spec.get("chain_id") or "")
            if pref:
                reserved_ids.add(pref)

    assigned_ids: set[str] = set()
    bound_entities: list[BoundEntity] = []
    for spec, inst, err in matched_rows:
        ek = spec.get("entity_kind") or (inst.entity_kind if inst else "missing")
        pref = spec.get("preferred_out_id") or (inst.auth_asym_id if inst else spec.get("chain_id") or "")
        if ek == "polymer":
            out_cid = _pick_unused_chain_id(assigned_ids, preferred=pref or None)
        else:
            # Co-chain ligand cannot steal a reserved polymer chain ID!
            if pref and pref not in assigned_ids and pref not in reserved_ids:
                out_cid = pref
                assigned_ids.add(out_cid)
            else:
                out_cid = _pick_unused_chain_id(assigned_ids | reserved_ids, preferred=None)
                assigned_ids.add(out_cid)

        src_auth = spec.get("source_chain_id") or (inst.auth_asym_id if inst else spec.get("chain_id") or out_cid)
        src_label = spec.get("label_asym_id") or (inst.label_asym_id if inst else "")
        ccds = tuple(spec.get("ccd_codes") or (([inst.comp_id] if inst and inst.entity_kind == "ligand" else [])))
        smiles = str(spec.get("smiles") or "").strip()
        if smiles and not spec.get("ccd_codes"):
            # Explicit SMILES declaration without explicit CCD: don't auto-populate ccd_codes from observed comp_id
            ccds = ()

        rec = reconcile_entity_identity(
            inst,
            declared_kind=ek,
            declared_polymer_type=spec.get("polymer_type"),
            declared_sequence=spec.get("sequence") or None,
            declared_ccd_codes=spec.get("ccd_codes") or (),
            declared_smiles=smiles or None,
            ccd_lookup=ccd_lookup,
        )
        detail = err if (inst is None and err) else rec.get("detail")
        final_ek = ek if inst is not None else ("missing" if ek == "missing" else ek)
        final_pt = (inst.polymer_type if inst and inst.entity_kind == "polymer" else spec.get("polymer_type"))
        final_seq = (spec.get("sequence") or (inst.sequence if inst else "")) if final_ek == "polymer" else ""

        bound_entities.append(
            BoundEntity(
                output_chain_id=out_cid,
                role=spec.get("role", "receptor"),
                entity_kind=final_ek,
                polymer_type=final_pt,
                sequence=final_seq,
                ccd_codes=ccds,
                smiles=smiles,
                source_auth_asym_id=src_auth,
                source_label_asym_id=src_label,
                instance=inst,
                identity_status=rec["status"],
                identity_detail=detail,
                conserved=rec.get("conserved"),
                mutation_count=rec.get("mutation_count"),
                auto_generated_complement=bool(spec.get("auto_generated_complement")),
            )
        )

        if expand_dna_complement and final_ek == "polymer" and final_pt == "dna" and final_seq and not spec.get("auto_generated_complement"):
            comp_cid = _pick_unused_chain_id(assigned_ids | reserved_ids, preferred=None)
            assigned_ids.add(comp_cid)
            bound_entities.append(
                BoundEntity(
                    output_chain_id=comp_cid,
                    role=spec.get("role", "receptor"),
                    entity_kind="polymer",
                    polymer_type="dna",
                    sequence=revcomp_dna(final_seq),
                    ccd_codes=(),
                    smiles="",
                    source_auth_asym_id=comp_cid,
                    source_label_asym_id="",
                    instance=None,
                    identity_status="confirmed",
                    identity_detail=None,
                    auto_generated_complement=True,
                )
            )

    # Build target_chain_map & target_subchain_map strictly from bound NON-complement receptors (polymers first)
    non_comp_receptors = [e for e in bound_entities if e.role == "receptor" and not e.auto_generated_complement]
    auth_counts: dict[str, int] = {}
    for e in non_comp_receptors:
        if e.source_auth_asym_id:
            auth_counts[e.source_auth_asym_id] = auth_counts.get(e.source_auth_asym_id, 0) + 1

    tmap: dict[str, str] = {}
    tsub_map: dict[str, str] = {}
    for want_poly in (True, False):
        for e in non_comp_receptors:
            if (e.entity_kind == "polymer") != want_poly:
                continue
            if e.source_label_asym_id:
                tsub_map.setdefault(e.source_label_asym_id, e.output_chain_id)
            if e.source_auth_asym_id:
                if auth_counts.get(e.source_auth_asym_id, 0) > 1 and e.source_label_asym_id:
                    tmap.setdefault(f"{e.source_auth_asym_id}:{e.source_label_asym_id}", e.output_chain_id)
                else:
                    tmap.setdefault(e.source_auth_asym_id, e.output_chain_id)

    return BoundSelection(
        bundle=bundle,
        entities=tuple(bound_entities),
        target_chain_map=tmap,
        target_subchain_map=tsub_map,
        unresolved_reasons=tuple(unresolved),
    )
