"""Compare the evaluated sites and bonds on an explicitly bound coordinate handoff."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import math

from .parser import parse_structure_text

#: Hashed with the facts, so that another serialisation is another digest, never an edit of this one.
DIGEST_VERSION = "gx.conformer_digest/3"


def _partner(conn, side, model):
    """An end of an undirected bond, including its atom alternate and crystal instance."""
    def value(field):
        return getattr(conn, f"ptnr{side}_{field}")

    image = value("symmetry")
    op = model.image_operation(image)
    site = conn.resolve_partner(side, model.chains.values())
    symmetry = op.triplet() if op is not None else ("unknown", image)
    if site:
        r, name = site
        return (r.auth_asym_id, r.label_asym_id, r.auth_seq_id, r.label_seq_id, r.ins_code,
                name, r.comp_id, value("alt_id"), symmetry)
    return (value("auth_asym_id"), value("label_asym_id"), value("auth_seq_id"),
            value("label_seq_id"), value("pdb_ins_code"), value("atom_id"), value("comp_id"),
            conn.partner_names[side-1] if conn.partner_names else (), value("alt_id"),
            symmetry)


def _model_facts(model, chains):
    # Use the same atom instances and selected model as measurement. A repeated
    # instance remains a repeated deposition; the file's row numbers are immaterial.
    # A number that is not finite reads as None, so that the same file reads as the same facts.
    # conformer_digest hashes what this reads: reading anything else is another DIGEST_VERSION.
    atoms = Counter(
        (a.auth_asym_id, a.label_asym_id, a.auth_seq_id, a.ins_code, a.label_seq_id,
         a.comp_id, a.atom_name, a.auth_atom_id or a.atom_name, a.auth_comp_id or a.comp_id,
         a.alt_id, a.element, a.occupancy if math.isfinite(a.occupancy) else None,
         tuple(x if math.isfinite(x) else None for x in a.coord))
        for a in model.raw_atoms if not chains or a.auth_asym_id in chains or a.label_asym_id in chains
    )
    if not atoms:
        raise ValueError("No evaluated atom coordinates")
    bonds = Counter()
    for conn in model.struct_conns:
        if not conn.covalent:
            continue
        ends = [_partner(conn, side, model) for side in (1, 2)]
        if chains and not all(end[0] in chains or end[1] in chains for end in ends):
            continue
        bonds[(conn.conn_type_id, frozenset(ends))] += 1
    constructs = tuple(
        (
            chain.chain_id,
            chain.label_asym_id,
            tuple(sorted((int(pos), str(mon).strip().upper()) for pos, mon in chain.construct_positions.items())),
        )
        for chain in sorted(model.chains.values(), key=lambda c: (c.chain_id, c.label_asym_id))
        if chain.construct_positions and (not chains or chain.chain_id in chains or chain.label_asym_id in chains)
    )
    polymer_types = tuple(
        (chain.chain_id, chain.label_asym_id, chain.polymer_type)
        for chain in sorted(model.chains.values(), key=lambda c: (c.chain_id, c.label_asym_id))
        if not chains or chain.chain_id in chains or chain.label_asym_id in chains
    )
    return atoms, bonds, constructs, polymer_types


def coordinate_facts(data, *, model_id=None, chains=(), inherited_selection=False):
    """Compare one bound model, a deposited representative, or the unresolved ensemble."""
    model = parse_structure_text(data.decode("utf-8"))
    if model_id is not None:
        # Exporters may renumber the sole forwarded model. Its selected atoms
        # and bonds must still agree; an explicit missing model never falls back.
        if not inherited_selection or model.models:
            model = model.select_model(model_id)
        return _model_facts(model, chains)
    if model.models and not model.representative_model_id:
        return {number: _model_facts(member, chains) for number, member in model.models.items()}
    return _model_facts(model, chains)


def _text(value):
    return json.dumps(value, separators=(",", ":"))


def _plain(value):
    """A fact as JSON: tuples as lists, and the ends of a bond, which have no order, in the order of their text.

    A coordinate written as -0.0 is the fact written as 0.0, since the facts compare equal; adding 0.0 makes it so.
    """
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    if isinstance(value, frozenset):
        return sorted((_plain(item) for item in value), key=_text)
    if isinstance(value, float):
        return value + 0.0
    return value


def conformer_digest(facts):
    """The SHA-256 of what coordinate_facts read: equal facts give equal digests, and other facts other digests."""
    def counted(counter):
        return sorted(([_plain(key), count] for key, count in counter.items()), key=_text)

    def model(atoms, bonds, constructs=(), polymer_types=()):
        return [counted(atoms), counted(bonds), _plain(constructs), _plain(polymer_types)]

    body = ({"models": sorted(([number, model(*member)] for number, member in facts.items()), key=_text)}
            if isinstance(facts, dict) else model(*facts))
    return hashlib.sha256(_text([DIGEST_VERSION, body]).encode()).hexdigest()
