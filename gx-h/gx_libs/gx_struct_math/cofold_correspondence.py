"""Correspondence between a model request and residues observed in one output chain."""
from collections import Counter
from math import isfinite

from .lineage import compare_declared_sequence


def corresponding_residues(source, result):
    """Join two sets of numbered residues, preserving only unique identities on both sides."""
    reference_counts = Counter(key for key, _ in source)
    output_counts = Counter(key for key, _ in result)
    by_key = dict(result)
    return [(key, residue, by_key[key]) for key, residue in source
            if key is not None and reference_counts[key] == output_counts[key] == 1]


def paired_ca(reference, observed, *, numbering):
    """Intersect confirmed residues before selecting C-alphas on either side.

    Protenix numbers the submitted polymer positions from one. The AF2 writer
    carries the template's author number and insertion code into its output.
    The caller supplies the two corresponding chains explicitly.
    """
    def author_key(residue):
        number = residue.get("auth_seq_id")
        return (number, residue.get("ins_code") or "") if number is not None else None

    if numbering == "submitted":
        source = list(enumerate(reference, 1))
        result = [(r["label_seq_id"], r) for r in observed]
    elif numbering == "author":
        source = [(author_key(r), r) for r in reference]
        result = [(author_key(r), r) for r in observed]
    else:
        raise ValueError(f"Unknown residue correspondence {numbering!r}")
    left, right = [], []
    for _, residue, other in corresponding_residues(source, result):
        if residue["comp_id"] != other["comp_id"]:
            continue
        a, b = residue["atoms"].get("CA"), other["atoms"].get("CA")
        if a is not None and b is not None and all(isfinite(x) for point in (a, b) for x in point):
            left.append(a)
            right.append(b)
    return left, right


def output_sequence_identity(reference, observed, submitted_sequence):
    """Read sequence and chemical components independently from the observed polymer."""
    sequence = "".join(r["aa1"] for r in observed)
    status = compare_declared_sequence(submitted_sequence, sequence)
    if status == "MATCH" and [r["comp_id"] for r in reference] != [r["comp_id"] for r in observed]:
        status = "MISMATCH"
    return {"status": status, "submitted_sequence": submitted_sequence, "observed_sequence": sequence}


def protenix_output_chains(observed, requested):
    """Join submitted entity numbers to chain identities in the observed polymers."""
    assigned = {}
    unnamed = set()
    for chain, residues in observed.items():
        ids = {r.get("label_entity_id") for r in residues} - {None, ""}
        if len(ids) > 1:
            return {}
        entity = next(iter(ids), "")
        if not entity.isdecimal():
            unnamed.add(chain)
        else:
            assigned.setdefault(entity, []).append(chain)
    mapped = {}
    for index, name in enumerate(requested, 1):
        choices = assigned.get(str(index), ())
        # The serialized request contains exactly one copy per entity.
        if len(choices) > 1:
            return {}
        if choices:
            mapped[name] = choices[0]

    # Infer only among unassigned chains; an explicit entity always retains
    # its assignment, even if its author name resembles another request.
    for name in requested.keys() - mapped.keys():
        if name in unnamed:
            mapped[name] = name
            unnamed.remove(name)
    remaining = requested.keys() - mapped.keys()
    sequences = {ch: "".join(r["aa1"] for r in observed[ch]) for ch in unnamed}
    for name in sorted(remaining):
        sequence = requested[name]
        choices = [ch for ch in unnamed if sequences[ch] == sequence]
        if len(choices) == 1 and sum(requested[other] == sequence for other in remaining) == 1:
            mapped[name] = choices[0]
            unnamed.remove(choices[0])
    # With all other request entities bound, a substituted last polymer can
    # still be identified without assuming that its sequence is correct.
    remaining = requested.keys() - mapped.keys()
    if len(remaining) == len(unnamed) == 1:
        mapped[remaining.pop()] = unnamed.pop()
    return mapped if len(mapped) == len(requested) else {}
