"""Molecular and temperature inputs shared by the binder and isolated prediction workers."""
import math


def substrate(document, parent):
    smiles = document.get("substrate_smiles") or document.get("smiles")
    if not isinstance(smiles, str) or not smiles.strip():
        raise ValueError("substrate requires substrate_smiles")
    if document.get("parent_id") and document["parent_id"] != parent:
        raise ValueError("Substrate parent_id differs from panel parent_id")
    identity = document.get("substrate_id") or document.get("substrate_inchikey") or smiles
    return {"substrate_smiles": smiles.strip(), "substrate_id": identity,
            "substrate_name": document.get("substrate_name") or identity,
            **{key: document[key] for key in ("substrate_inchikey", "reaction_direction", "reaction_smiles",
                                               "kcat_reactant_smiles") if key in document}}


def temperature(document):
    value = document.get("temperature_c")
    if type(value) not in (float, int) or not math.isfinite(value) or value <= -273.15:
        raise ValueError("temperature requires finite temperature_c above absolute zero")
    return float(value)
