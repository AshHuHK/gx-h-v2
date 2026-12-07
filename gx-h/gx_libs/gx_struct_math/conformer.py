"""Compare the deposited facts of coordinates connected by an explicit artifact handoff."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

import gemmi


def _value(tag, token):
    if token in (".", "?"):
        return ("missing", token)
    text = gemmi.cif.as_string(token)
    if tag.startswith(("_atom_site.cartn_", "_cell.length_", "_cell.angle_")) or tag in {
            "_atom_site.occupancy", "_atom_site.b_iso_or_equiv", "_struct_conn.pdbx_dist_value"}:
        try:
            number = Decimal(text)
            if number.is_finite():
                return ("number", number)
        except InvalidOperation:
            pass
    return ("text", text)


def coordinate_facts(data):
    """Identity of the deposited sites, bonds and crystal frame on an admitted coordinate handoff."""
    try:
        block = gemmi.cif.read_string(data).sole_block()
    except ValueError:
        block = gemmi.read_pdb_string(data).make_mmcif_block()
    if not block.find_values("_atom_site.Cartn_x"):
        raise ValueError("No deposited atom coordinates")
    categories = {}
    for category in ("_atom_site.", "_struct_conn.", "_cell.", "_symmetry.", "_space_group_symop."):
        table = block.find_mmcif_category(category)
        if not table:
            continue
        descriptive = {"_atom_site.id", "_struct_conn.id", "_struct_conn.details",
                       "_struct_conn.pdbx_dist_value", "_cell.entry_id", "_symmetry.entry_id"}
        fields = [(tag.lower(), i) for i, tag in enumerate(table.tags) if tag.lower() not in descriptive]
        ordered = sorted(fields)
        categories[category.lower()] = (tuple(tag for tag, _ in ordered),
            sorted(tuple(_value(tag, row[i]) for tag, i in ordered) for row in table))
    return categories
