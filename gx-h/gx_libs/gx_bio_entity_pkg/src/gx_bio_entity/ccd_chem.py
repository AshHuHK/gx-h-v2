"""Structured `gemmi.cif` dehydrated `userCCD` builder for cyclic/D-AA AF3 requests.

Replaces hand-rolled line/column CIF text manipulation with Gemmi 0.7.5's native mmCIF
AST (`gemmi.cif.read_file`, `Block`, `Loop`) so OXT/HXT stripping and ordinal renumbering
are immune to quoting, whitespace, or column-order variations across wwPDB CCD entries.
"""
from __future__ import annotations

from pathlib import Path

import gemmi

_DROP_ATOMS = frozenset({"OXT", "HXT"})
_DROP_CATEGORIES = (
    "_pdbx_chem_comp_descriptor.",
    "_pdbx_chem_comp_identifier.",
    "_pdbx_chem_comp_audit.",
)


def _strip_loop_rows(
    block: gemmi.cif.Block,
    prefix: str,
    *,
    new_comp_id: str,
    drop_cols: tuple[str, ...],
    comp_id_cols: tuple[str, ...],
    ordinal_col: str,
) -> None:
    """Filter rows from a CIF loop cleanly using Gemmi's tag-indexed Loop API."""
    loop = None
    for item in block:
        if item.loop is not None and any(t.startswith(prefix) for t in item.loop.tags):
            loop = item.loop
            break
    if loop is None:
        return
    tags = list(loop.tags)
    width = len(tags)
    if width == 0:
        return
    nrows = loop.length()
    drop_idxs = [tags.index(prefix + c) for c in drop_cols if (prefix + c) in tags]
    cid_idxs = [tags.index(prefix + c) for c in comp_id_cols if (prefix + c) in tags]
    ord_idx = tags.index(prefix + ordinal_col) if (prefix + ordinal_col) in tags else None

    kept_rows: list[list[str]] = []
    ordinal = 0
    for r in range(nrows):
        row = [loop[r, c] for c in range(width)]
        if any(gemmi.cif.as_string(row[di]).strip().upper() in _DROP_ATOMS for di in drop_idxs):
            continue
        ordinal += 1
        for ci in cid_idxs:
            row[ci] = new_comp_id
        if ord_idx is not None:
            row[ord_idx] = str(ordinal)
        kept_rows.append(row)

    loop.set_all_values([[row[c] for row in kept_rows] for c in range(width)])


def build_dehydrated_ccd_block(ccd_mirror: str | Path, comp_id: str) -> tuple[str, str]:
    """Build an OXT/HXT-stripped `userCCD` mmCIF block `GX_<COMP>` via `gemmi.cif`."""
    comp = str(comp_id or "").strip().upper()
    if not comp:
        raise ValueError("comp_id must be non-empty")
    new_id = f"GX_{comp}"
    mirror = Path(ccd_mirror)
    src = mirror / comp[0] / comp / f"{comp}.cif"
    if not src.is_file():
        # Support flat layout fallback if a test directory places <COMP>.cif directly under ccd_mirror
        alt = mirror / f"{comp}.cif"
        if alt.is_file():
            src = alt
        else:
            raise FileNotFoundError(f"CCD definition for {comp} missing at {src}")

    doc = gemmi.cif.read_file(str(src))
    if len(doc) == 0:
        raise ValueError(f"Empty CCD mmCIF file: {src}")
    block = doc[0]
    block.name = new_id

    block.set_pair("_chem_comp.id", new_id)
    block.set_pair("_chem_comp.mon_nstd_parent_comp_id", comp)
    block.set_pair("_chem_comp.three_letter_code", new_id)

    # Remove descriptor / identifier / audit metadata categories cleanly via Gemmi Item.erase()
    for item in block:
        if item.pair is not None and item.pair[0].startswith(_DROP_CATEGORIES):
            item.erase()
        elif item.loop is not None and any(t.startswith(_DROP_CATEGORIES) for t in item.loop.tags):
            item.erase()

    _strip_loop_rows(
        block,
        "_chem_comp_atom.",
        new_comp_id=new_id,
        drop_cols=("atom_id",),
        comp_id_cols=("comp_id", "pdbx_component_comp_id"),
        ordinal_col="pdbx_ordinal",
    )
    _strip_loop_rows(
        block,
        "_chem_comp_bond.",
        new_comp_id=new_id,
        drop_cols=("atom_id_1", "atom_id_2"),
        comp_id_cols=("comp_id",),
        ordinal_col="pdbx_ordinal",
    )

    text = block.as_string()
    if not text.endswith("\n"):
        text += "\n"
    return new_id, text
