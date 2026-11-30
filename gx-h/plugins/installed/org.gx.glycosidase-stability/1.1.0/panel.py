"""Map the same reference substitutions onto a verified glycosidase backbone for both models."""
import hashlib
import json
import math
from itertools import groupby
from pathlib import Path

AMINO = dict(zip(
    "ALA CYS ASP GLU PHE GLY HIS ILE LYS LEU MET ASN PRO GLN ARG SER THR VAL TRP TYR".split(),
    "ACDEFGHIKLMNPQRSTVWY",
))
BACKBONE = {"N", "CA", "C", "O"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def parse_panel(panel):
    required = {"schema", "parent_id", "chain", "sequence_sha256", "variants"}
    if not isinstance(panel, dict) or set(panel) != required or panel["schema"] != "gx.glycosidase_stability_panel/1":
        raise ValueError("Expected a gx.glycosidase_stability_panel/1 panel with unlabeled single substitutions.")
    parents = json.loads(Path(__file__).with_name("parents.json").read_bytes())["parents"]
    parent = parents.get(panel["parent_id"])
    if parent is None:
        raise ValueError("No verified reference sequence and mapped structure for this glycosidase parent.")
    sequence = parent["sequence"]
    if digest(sequence.encode("ascii")) != panel["sequence_sha256"]:
        raise ValueError("The panel sequence digest differs from the registered parent.")
    if not any(s["chain"] == panel["chain"] for s in parent["structures"]):
        raise ValueError("No mapped structure for the requested chain of this parent.")
    if not isinstance(panel["variants"], list) or not panel["variants"]:
        raise ValueError("Supply at least one single substitution.")
    seen_ids, seen_substitutions = set(), set()
    for row in panel["variants"]:
        if not isinstance(row, dict) or set(row) != {"id", "position", "wild_type", "mutant"}:
            raise ValueError("Each panel row must contain only id, position, wild_type and mutant.")
        name, pos, wt, mut = (row[k] for k in ("id", "position", "wild_type", "mutant"))
        if not isinstance(name, str) or not name.strip() or name in seen_ids:
            raise ValueError("Expected a distinct nonempty variant ID.")
        if type(pos) is not int or not 1 <= pos <= len(sequence) or wt != sequence[pos - 1]:
            raise ValueError(f"Parent position or wild type does not match for {name}.")
        if mut not in AMINO.values() or mut == wt or (pos, mut) in seen_substitutions:
            raise ValueError(f"Expected a distinct single amino-acid substitution for {name}.")
        seen_ids.add(name)
        seen_substitutions.add((pos, mut))
    return parent


def backbone(data, mapping, sequence):
    """Use the registered contiguous, resolved segment. Both upstream parsers count from zero."""
    start, end = mapping["auth_start"], mapping["auth_end"]
    residues = {}
    for line in data.decode("ascii").splitlines():
        if line.startswith("ENDMDL"):
            break
        if not line.startswith("ATOM  ") or line[21:22] != mapping["chain"]:
            continue
        auth = int(line[22:26])
        if not start <= auth <= end:
            continue
        if line[26] != " ":
            raise ValueError(f"The registered linear residue map excludes insertion codes at {auth}.")
        atom, alt = line[12:16].strip(), line[16]
        if atom not in BACKBONE or alt not in (" ", "A"):
            continue
        pos = mapping["reference_start"] + auth - start
        if AMINO.get(line[17:20]) != sequence[pos - 1]:
            raise ValueError(f"The structure backbone disagrees with parent position {pos}.")
        if not all(math.isfinite(float(line[i:i+8])) for i in (30, 38, 46)):
            raise ValueError(f"Invalid backbone coordinates at parent position {pos}.")
        atoms = residues.setdefault(auth, {})
        if atom not in atoms or alt == " ":
            atoms[atom] = line[:16] + " " + line[17:21] + "A" + f"{auth-start+1:4d}" + line[26:]
    lines = []
    for auth in range(start, end + 1):
        atoms = residues.get(auth, {})
        if set(atoms) != BACKBONE:
            raise ValueError(f"Missing backbone at structure residue {auth}.")
        lines.extend(atoms[a] for a in ("N", "CA", "C", "O"))
    return ("\n".join([*lines, "TER", "END"]) + "\n").encode("ascii")


def prepare(panel_path, structure_path, out):
    panel_bytes, structure_bytes = Path(panel_path).read_bytes(), Path(structure_path).read_bytes()
    panel = json.loads(panel_bytes)
    parent = parse_panel(panel)
    structure_hash = digest(structure_bytes)
    mapping = next((s for s in parent["structures"] if s["sha256"] == structure_hash and s["chain"] == panel["chain"]), None)
    if mapping is None:
        raise ValueError("The supplied coordinates do not match a mapped structure for this parent and chain.")
    normalized = backbone(structure_bytes, mapping, parent["sequence"])
    first_pos = mapping["reference_start"]
    length = mapping["auth_end"] - mapping["auth_start"] + 1
    variants = []
    for row in panel["variants"]:
        index = row["position"] - first_pos
        if not 0 <= index < length:
            raise ValueError(f"No resolved backbone for {row['id']}.")
        variants.append(dict(row, model_index=index))
    panel.update(panel_sha256=digest(panel_bytes), structure_sha256=structure_hash,
                 structure_kind=mapping["structure_kind"], structure_source=mapping["source"],
                 normalized_backbone_sha256=digest(normalized), first_resolved_position=first_pos,
                 n_resolved=length)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    model_structure = out / "parent-backbone.pdb"
    model_structure.write_bytes(normalized)
    return panel, model_structure, variants


def write_report(out, panel, variants, scores, *, method, unit, direction, metadata):
    if scores.keys() != {v["id"] for v in variants} or not all(
            type(s) in (float, int) and math.isfinite(s) for s in scores.values()):
        raise ValueError("The model must return one finite native score per submitted substitution.")
    if direction not in ("lower_is_more_stable", "higher_is_more_stable"):
        raise ValueError("Unknown model score direction.")
    ordered = sorted(scores, key=scores.get, reverse=direction == "higher_is_more_stable")
    ranks, start = {}, 1
    for _, group in groupby(ordered, scores.get):
        ids = list(group)
        ranks.update(dict.fromkeys(ids, start + (len(ids) - 1) / 2))
        start += len(ids)
    report = {k: v for k, v in panel.items() if k not in ("schema", "variants")}
    report.update(schema="gx.glycosidase_stability_scores/1", method=method, unit=unit, direction=direction,
                  n_requested=len(variants), n_scored=len(scores), metadata=metadata,
                  rows=[dict(row, score=scores[row["id"]], rank=ranks[row["id"]]) for row in variants])
    (Path(out) / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
