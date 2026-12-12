"""Three-layer scientific verification receipts & Draft 2020-12 Schema validation.

Runs STRICTLY OUTSIDE SQLite write transactions (`assert not conn.in_transaction`):
  Layer 1 — Frozen Intent: `TargetSpec` / `parent_cohort` / `evaluation_criteria` / `input_structure` SHAs
  Layer 2 — Model Actual-Read Receipts: Boltz@5 preflight (`boltz-parse-verification.json`),
            AF3 actual `modelSeeds`/templates & unique `(seed, sample)` conformer deduplication,
            MSA actual read counts (`n_msa` / `msa_depth`).
  Layer 3 — Independent Coordinate Recomputation (`gx_struct_math`):
            - Tetrahedral signed chiral volume V vs reference/declared chirality (`6BEN` F1)
            - Specified-endpoint closure distance, `_struct_conn`, residual `OXT`
            - Source-aware atom masking (`occupancy <= 0` preserved, `(0,0,0)` origin sidechains stripped,
              `valid_backbone_fraction` & `valid_sidechain_atom_fraction`) (`6EQE` F3/F4)
            - Decoupled intra-ring clashes, cross-interface severe clashes `< 2.0 A`,
              clash-filtered hotspots (`< 2.0 A` excluded from `< 4.0 A`) (`7ZKR` F5)
            - Full locked-receptor sequence conservation against `TargetSpec` (`1QYS` F2)
  Schema — Draft 2020-12 JSON Schema validation against `contracts/science_io.schema.json`.
  Eligibility — Per-(member_id, structure_sha256, downstream_purpose) consumption eligibility records
                bound strictly to the final staged/published byte SHA-256s.
"""
from __future__ import annotations

from functools import lru_cache
from itertools import islice
import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Mapping, Sequence
import zlib

import gx_struct_math as sm
from gx_struct_math import conformer
from gx_struct_math.parser import _extract_cif_loops, _parse_int

from .. import config
from ..artifacts import ArtifactService
from ..domain import ids
from ..errors import GxError
from ..jobs.verification import RECEIPT_SCHEMA, NotApplicable, OutputVerifier
from . import consumption_gate, handoff_adapters


# Observable telemetry counters for offline fast-path & benchmark audits
_SETTLE_VERIFICATION_STATS: dict[str, int] = {
    "fast_path_skips": 0,
    "verified_jobs": 0,
    "coordinate_files_scanned": 0,
    "schema_docs_checked": 0,
}


def get_settle_verification_stats() -> dict[str, int]:
    return dict(_SETTLE_VERIFICATION_STATS)


def reset_settle_verification_stats() -> None:
    for k in _SETTLE_VERIFICATION_STATS:
        _SETTLE_VERIFICATION_STATS[k] = 0


_NON_STRUCTURAL_ARCHIVE_CAPABILITIES: frozenset[str] = frozenset({
    "arxiv-search", "arxiv-fetch", "pubmed-search", "pubmed-fetch",
    "europepmc-search", "europepmc-fetch", "literature-search", "literature-fetch",
    "literature-archive", "social-workflow-search", "yeast-enzyme-evidence",
    "yeast-enzyme-lookup", "yeast-enzyme-index", "yeast-enzyme-mcp",
    "yeast-enzyme-uniprot", "text-archive", "document-archive",
})

_NON_STRUCTURAL_ARTIFACT_KINDS: frozenset[str] = frozenset({
    "literature_record", "literature_attachment", "paper_attachment",
    "article_attachment", "document_archive", "text_archive", "citation_bundle",
    "search_results", "web_extract", "markdown_report", "plain_text", "attachment",
})

_COORDINATE_KINDS = frozenset({
    "mmcif_structure", "pdb_structure", "predicted_structure", "refolded_complex",
    "designed_structure", "predicted_mmcif", "pdb", "structure",
})
_GOVERNED_SCIENTIFIC_KINDS = _COORDINATE_KINDS | {
    "gx_candidate_cohort", "candidate_cohort", "gx_target_spec", "gx_evaluation_criteria",
    "consensus_verdict", "interface_metrics", "stage1_qc",
}


def _coordinate_output(name, kind):
    if kind in _COORDINATE_KINDS:
        return True
    if kind in _NON_STRUCTURAL_ARTIFACT_KINDS or kind in _GOVERNED_SCIENTIFIC_KINDS or kind in ("json_report", "feature_bundle"):
        return False
    # Legacy generic or provider-specific file / directory declarations used a path.
    return name.lower().endswith((".pdb", ".cif", ".mmcif"))


def settlement_verifier() -> OutputVerifier:
    """The backend chooses the verifier independently of the submitted outputs."""
    return OutputVerifier(sm.OPERATOR_VERSION, _verify_for_settlement)


def _verify_for_settlement(*, raw_outputs, documents_out, manifest_doc, **job):
    if not should_run_scientific_verification(
        job["capability"], job["admission"], raw_outputs, documents_out, manifest_doc=manifest_doc
    ):
        return NotApplicable("outside the verifier's declared scope")
    receipt = verify_staged_job_outputs(**job)
    if receipt.get("applicable") is False:
        return NotApplicable(receipt["reason"])
    # Older in-process evaluators can supply just their member assessments.
    # Bind these here, never fill in missing fields on a versioned receipt.
    if receipt.get("consumption_eligibility") and not any(
        field in receipt for field in ("schema", "operator_version", "job_id", "run_id", "capability", "published_outputs")
    ):
        return dict(receipt, schema=RECEIPT_SCHEMA, operator_version=sm.OPERATOR_VERSION,
                    job_id=job["job_id"], run_id=job["run_id"], capability=job["capability"],
                    published_outputs=[{"output_name": name, "sha256": sha}
                                       for name, (_, sha) in sorted(job["staged_files"].items())])
    return receipt


def should_run_scientific_verification(
    capability: str,
    admission: Mapping[str, Any] | None,
    raw_outputs: Sequence[Mapping[str, Any]] | None,
    documents_out: Mapping[str, tuple[str, Any]] | None,
    *, manifest_doc: Mapping[str, Any] | None = None,
) -> bool:
    """Contract-driven fast-path classifier executed BEFORE reading any staged coordinate or schema.

    - Literature, text, citation, search, or attachment archive jobs settle on the fast path
      with 0 coordinate reads, 0 structure schema scans, and 0 model calls — even if an article
      carries an attached .pdb/.cif file or its path/text mentions a target or plugin name.
    - Governed structural / sequence-design / evaluation jobs run full 3-layer verification.
    """
    cap_base = str(capability or "").strip().split("@")[0].lower()
    if cap_base in _NON_STRUCTURAL_ARCHIVE_CAPABILITIES:
        _SETTLE_VERIFICATION_STATS["fast_path_skips"] += 1
        return False

    # Check declared output port roles / artifact kinds from producer contract
    out_kinds: set[str] = set()
    has_non_archive_struct = False
    for item in raw_outputs or ():
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("artifact_kind") or item.get("kind") or "").strip().lower()
        role = str(item.get("output_role") or item.get("role") or "").strip().lower()
        if kind:
            out_kinds.add(kind)
        if kind in _NON_STRUCTURAL_ARTIFACT_KINDS or role in ("literature_attachment", "text_archive", "attachment"):
            continue
        if kind in _GOVERNED_SCIENTIFIC_KINDS:
            has_non_archive_struct = True
        name = str(item.get("name") or "").lower()
        if name.endswith(("boltz-parse-verification.json", "candidate-cohort.json", "consensus-verdict.json", "stage1-qc.json")):
            has_non_archive_struct = True
        if _coordinate_output(name, kind):
            has_non_archive_struct = True

    for doc_name, entry in (documents_out or {}).items():
        kind = str(entry[0] if isinstance(entry, tuple) and entry else "").strip().lower()
        doc = entry[1] if isinstance(entry, tuple) and len(entry) > 1 else None
        if kind:
            out_kinds.add(kind)
        if kind in _NON_STRUCTURAL_ARTIFACT_KINDS:
            continue
        if kind in _GOVERNED_SCIENTIFIC_KINDS:
            has_non_archive_struct = True
        if isinstance(doc, Mapping):
            sch = str(doc.get("schema") or "")
            if sch.startswith(("gx.candidate_cohort/", "gx.target_spec/", "gx.evaluation_criteria/", "gx.boltz_parse_verification/")):
                has_non_archive_struct = True
        if str(doc_name).lower().endswith(("boltz-parse-verification", "candidate-cohort", "consensus-verdict", "stage1-qc")):
            has_non_archive_struct = True

    if has_non_archive_struct:
        return True

    # If admission inputs explicitly declare a governed target_spec / evaluation_criteria and
    # outputs are not pure non-structural archive kinds, verify.
    if out_kinds and out_kinds <= _NON_STRUCTURAL_ARTIFACT_KINDS:
        _SETTLE_VERIFICATION_STATS["fast_path_skips"] += 1
        return False
    adm_inputs = (admission or {}).get("inputs") if isinstance(admission, Mapping) else ()
    from ..capabilities.manifest import handoff_port_purposes
    purposes = handoff_port_purposes(manifest_doc)
    for inp in adm_inputs or ():
        role = str(inp.get("role") or "") if isinstance(inp, Mapping) else ""
        if role in purposes or "default" in purposes:
            if consumption_gate.resolve_port_purpose(capability, port_role=role, manifest_doc=manifest_doc)[1]:
                return True
        elif (role if purposes else role.lower()) in ("target_spec", "evaluation_criteria", "parent_cohort"):
            return True

    _SETTLE_VERIFICATION_STATS["fast_path_skips"] += 1
    return False


@lru_cache(maxsize=2)
def _load_science_io_schema() -> dict[str, Any]:
    path = config.HARNESS_ROOT / "contracts" / "science_io.schema.json"
    return json.loads(path.read_text(encoding="utf-8"))


_SCHEMA_REVISIONS = {"gx.evaluation_criteria/3": "evaluation_criteria_v3.schema.json"}


@lru_cache(maxsize=None)
def _draft202012_validator(revision=None):
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource

    archive = _load_science_io_schema()
    if revision is None:
        return Draft202012Validator(archive)
    directory = config.HARNESS_ROOT / "contracts"
    path = directory / revision
    registry = Registry().with_resource((directory / "science_io.schema.json").as_uri(), Resource.from_contents(archive))
    schema = dict(json.loads(path.read_bytes()), **{"$id": path.as_uri()})
    return Draft202012Validator(schema, registry=registry)


def _schema_error_lines(error):
    # Draft errors on a closed object point at its parent. Give the consumer the
    # unexpected field and its original value without embedding the entire document.
    if error.validator == "additionalProperties" and not error.schema.get("patternProperties"):
        for name in sorted(error.instance.keys() - error.schema.get("properties", {}).keys()):
            part = str(name).replace("~", "~0").replace("/", "~1")
            path = _schema_pointer(error.absolute_path) + "/" + part
            yield f"{path}: expected no additional property; actual {repr(error.instance[name])[:100]}"
        return
    if error.context:
        for child in error.context:
            yield from _schema_error_lines(child)
        return
    path = _schema_pointer(error.absolute_path) or "/"
    yield f"{path}: {error.message[:240]}"


def _schema_pointer(path):
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in path)


def _science_schema_errors(validator, doc):
    for error in validator.iter_errors(doc):
        if error.validator != "oneOf" or error.path:
            yield from _schema_error_lines(error)
            continue
        # Each released root branch has a distinct schema tag. Only that branch
        # explains a malformed versioned document; the sibling errors are expected.
        schema_id = doc["schema"]
        branches = validator.schema["oneOf"]
        for index, branch in enumerate(branches):
            definition = validator.schema["$defs"][branch["$ref"].rsplit("/", 1)[1]]
            if definition["properties"]["schema"]["const"] == schema_id:
                for cause in error.context:
                    if cause.relative_schema_path[0] == index:
                        yield from _schema_error_lines(cause)
                break
        else:
            yield f"/schema: expected a released science I/O schema; actual {schema_id!r}"


def validate_science_io_document(doc: Any) -> dict[str, Any]:
    """Validate versioned scientific outputs against the released Draft 2020-12 schema."""
    if not isinstance(doc, Mapping):
        return {"checked": True, "validator": "draft_2020_12", "valid": False, "errors": ["Document is not a JSON object"]}
    schema_id = str(doc.get("schema") or "")
    if not schema_id.startswith((
        "gx.candidate_cohort/",
        "gx.target_spec/",
        "gx.evaluation_criteria/",
        "gx.molecule_adjudication/",
        "gx.sci_verification_receipt/",
    )):
        return {"checked": False, "validator": "skipped_non_science_io", "valid": True, "errors": []}

    errors = list(islice(_science_schema_errors(_draft202012_validator(_SCHEMA_REVISIONS.get(schema_id)), dict(doc)), 25))
    return {
        "checked": True,
        "validator": "jsonschema.Draft202012Validator",
        "schema_id": schema_id,
        "valid": not errors,
        "errors": errors,
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_load_json_file(path: Path) -> dict[str, Any] | None:
    try:
        obj = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _closure_atoms(closure):
    """Identify the two named atoms exactly as the closure receipt reports them."""
    ends, names = closure.get("endpoints"), closure.get("atoms")
    if (not isinstance(closure.get("source_chain"), str)
            or not isinstance(ends, list) or len(ends) != 2 or not isinstance(names, list) or len(names) != 2
            or not all(isinstance(e, list) and len(e) == 2 and isinstance(e[0], str)
                       and isinstance(e[1], int) for e in ends) or not all(isinstance(n, str) for n in names)):
        return ()
    return tuple((closure["source_chain"], comp.upper(), seq, name) for (comp, seq), name in zip(ends, names))


def _deposited_chain_pairs(coordinates: Path | bytes, named_atoms=()):
    # The ordinary parser provides historical fallback names for absent columns. Dual
    # declarations require the literal identifiers on the original atoms of the measured model.
    raw = coordinates.read_bytes() if isinstance(coordinates, Path) else coordinates
    if raw.startswith(b"\x1f\x8b"):
        try:
            raw = gzip.decompress(raw)
        except (EOFError, OSError, zlib.error):
            return {}, {}, {}
    fields, rows = _extract_cif_loops(raw.decode("utf-8", errors="replace")).get("_atom_site", ([], []))
    if not {"_atom_site.auth_asym_id", "_atom_site.label_asym_id"}.issubset(fields):
        return {}, {}, {}
    fields = [name.removeprefix("_atom_site.") for name in fields]
    by_label, polymer_labels, measured_labels = {}, {}, {}
    # Replay the measured model of the historical signed single-model closure worker.
    model_col = fields.index("pdbx_pdb_model_num") if "pdbx_pdb_model_num" in fields else None
    for row in rows:
        if model_col is not None and row[model_col] != rows[0][model_col]:
            continue
        site = {name: value for name, value in zip(fields, row) if value not in (".", "?")}
        author, label = site.get("auth_asym_id"), site.get("label_asym_id")
        by_label.setdefault(label, set()).add(author)
        # label_seq_id identifies polymer rows including modified HETATM residues.
        if site.get("label_seq_id"):
            polymer_labels.setdefault(author, set()).add(label)
        atom = (author, (site.get("label_comp_id") or site.get("auth_comp_id") or "").upper(),
                _parse_int(site.get("auth_seq_id") or site.get("label_seq_id")),
                site.get("label_atom_id") or site.get("auth_atom_id"))
        if atom in named_atoms:
            measured_labels.setdefault(atom, set()).add(label)
    return by_label, polymer_labels, measured_labels


def _unassessed_closure_readings(spec, cohort, coordinates, structure_sha):
    """Bind a reported closure to the literal author/label pairs of the measured original."""
    if not isinstance(spec, Mapping) or not isinstance(cohort, Mapping):
        return {}
    entities = [e for e in spec.get("entities") or () if isinstance(e, Mapping)]
    # An explicit ligand/binder selects the subject. In receptor-only specifications the
    # declared targets select it by exclusion, so their identifiers also affect attribution.
    roles = [e.get("role") for e in entities]
    role = next((r for r in ("binder", "ligand") if r in roles), "target")
    subjects = [e for e in entities if e.get("role") == role]
    paired = [e for e in subjects if isinstance(e.get("chain"), str) and isinstance(e.get("label_asym_id"), str)]
    if not paired:
        return {}
    candidates = [(i, c) for i, c in enumerate(cohort.get("candidates") or ())
                  if isinstance(c, Mapping) and isinstance(c.get("closure"), Mapping)
                  and "measured" in c["closure"] and structure_sha and coordinates is not None
                  and isinstance(c.get("structure"), Mapping) and c["structure"].get("sha256") == structure_sha]
    if not candidates:
        return {}
    candidate_atoms = {i: _closure_atoms(c["closure"]) for i, c in candidates}
    named_atoms = {a for keys in candidate_atoms.values() for a in keys}
    deposited, polymer_labels, measured_labels = _deposited_chain_pairs(coordinates, named_atoms)
    pointers = {}
    for i, cand in candidates:
        source = cand["closure"].get("source_chain")
        affected = []
        for entity in paired:
            author, label = entity["chain"], entity["label_asym_id"]
            if role != "target" and len(subjects) > 1 and source not in (author, label):
                continue
            matches = deposited.get(label) == {author}
            if source == author and candidate_atoms[i]:
                matches = matches and all(measured_labels.get(atom) == {label} for atom in candidate_atoms[i])
            elif role == "target" and author in polymer_labels:
                matches = matches and label in polymer_labels[author]
            if not matches:
                affected.append(entity)
        if not affected:
            continue
        pairs = ", ".join(f"chain={e['chain']}, label_asym_id={e['label_asym_id']}" for e in affected)
        reason = f"The declared {pairs} does not uniquely identify the measured closure in sealed structure {structure_sha}."
        prefix = f"/candidates/{i}"
        pointers[prefix + "/closure/measured"] = reason
        for j, score in enumerate(cand.get("scores") or ()):
            if isinstance(score, Mapping) and score.get("metric") == "closure_distance_angstrom":
                pointers[f"{prefix}/scores/{j}/value"] = reason
        # The published counts include this measurement. Independent control counts remain usable.
        pointers["/denominators/passed"] = pointers["/denominators/evaluated"] = reason
    return pointers


def _extract_target_intent(target_spec: Mapping[str, Any] | None) -> dict[str, Any]:
    target_spec = target_spec if isinstance(target_spec, Mapping) else {}
    roles = sm.target_chain_roles(target_spec)
    hotspots = list(target_spec.get("hotspot_residues") or target_spec.get("hotspots") or ())
    dc = target_spec.get("design_constraints") if isinstance(target_spec.get("design_constraints"), Mapping) else {}
    ce = dc.get("closure_endpoints") if isinstance(dc.get("closure_endpoints"), Mapping) else {}
    chem_kind = handoff_adapters.extract_chemistry_kind(dc.get("chemistry"))
    return {
        "target_id": target_spec.get("target_id"),
        "target_chains": roles["target_chains"],
        "locked_receptors": roles["locked_receptors"],
        "binder_chains": roles["binder_chains"],
        "hotspots": hotspots,
        "chemistry": chem_kind,
        "cyclic_requested": dc.get("cyclic") is True,
        "declared_chiralities": dc.get("declared_chiralities"),
        "endpoint_a": dc.get("endpoint_a") or ce.get("endpoint_a") or ce.get("a"),
        "endpoint_b": dc.get("endpoint_b") or ce.get("endpoint_b") or ce.get("b"),
        "fixed_receptor_required": bool(roles["locked_receptors"]),
    }


def _extract_criteria_intent(criteria: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(criteria, Mapping):
        return {
            "bond_range_angstrom": None,
            "clash_cutoff_angstrom": 2.0,
            "contact_cutoff_angstrom": 4.0,
            "min_hotspot_hits": None,
            "max_pose_rmsd_angstrom": None,
            "max_inter_model_rmsd_angstrom": None,
            "chemistry": None,
            "closure_required": None,
        }
    dims = criteria.get("dimensions") if isinstance(criteria.get("dimensions"), Mapping) else {}
    geom = dims.get("geometry") if isinstance(dims.get("geometry"), Mapping) else {}
    site = dims.get("site_contact") if isinstance(dims.get("site_contact"), Mapping) else {}
    pose = dims.get("pose_preservation") if isinstance(dims.get("pose_preservation"), Mapping) else {}
    cons = dims.get("inter_model_consensus") if isinstance(dims.get("inter_model_consensus"), Mapping) else {}
    br = geom.get("bond_range_angstrom")
    bond_range = (float(br[0]), float(br[1])) if isinstance(br, (list, tuple)) and len(br) == 2 else None
    closure_req = geom.get("closure_required")
    return {
        "bond_range_angstrom": bond_range,
        "clash_cutoff_angstrom": float(geom.get("min_clash_angstrom") or 2.0),
        "contact_cutoff_angstrom": float(site.get("contact_cutoff_angstrom") or 4.0),
        "min_hotspot_hits": int(site["min_hotspot_hits"]) if site.get("min_hotspot_hits") is not None else None,
        "max_pose_rmsd_angstrom": float(pose["max_pose_rmsd_angstrom"]) if pose.get("max_pose_rmsd_angstrom") is not None else None,
        "max_inter_model_rmsd_angstrom": (
            float(cons["max_inter_model_rmsd_angstrom"])
            if cons.get("max_inter_model_rmsd_angstrom") is not None
            else None
        ),
        "chemistry": handoff_adapters.extract_chemistry_kind(geom.get("chemistry")),
        "closure_required": bool(closure_req) if isinstance(closure_req, bool) else None,
    }


_CYCLIC_CAPABILITY_BASES: frozenset[str] = frozenset({
    "rfd4-macrocycle-design",
    "rfpeptides-macrocycle-design",
    "macrocycle-boltzgen-generate",
    "colabdesign-macrocycle-design",
    "rosetta-macrocycle-bridge",
    "macrocycle-stage1-filter",
    "macrocycle-closure-check",
    "af2-macrocycle-cofold-eval",
    "af3-macrocycle-cofold-eval",
    "macrocycle-boltz2-cofold-eval",
    "protenix-macrocycle-cofold-eval",
    "protenix-20250630-macrocycle-cofold-eval",
    "eval-macrocycle-topology-chem",
    "eval-macrocycle-af2-cyclic-refold",
    "eval-macrocycle-orthogonal-consensus",
    "eval-macrocycle-interface-developability",
    "deposited-macrocycle-qc",
})

_NON_CYCLIC_CHEMISTRIES: frozenset[str] = frozenset({
    "linear", "complex", "protein", "globular", "monomer", "heterodimer", "multimer",
    "protein_complex", "acyclic", "none",
})

_BENIGN_COMP_ALIASES: dict[str, str] = {
    "HID": "HIS", "HIE": "HIS", "HIP": "HIS",
    "CYX": "CYS", "CYM": "CYS",
    "MSE": "MET",
}


def _norm_comp_id(comp: Any) -> str:
    tok = str(comp or "").strip().upper()
    return _BENIGN_COMP_ALIASES.get(tok, tok)


def _is_hex_sha256(val: Any) -> bool:
    if not isinstance(val, str) or len(val) != 64:
        return False
    return all(ch in "0123456789abcdefABCDEF" for ch in val)


def _candidate_declared_shas(cd: Mapping[str, Any]) -> tuple[str | None, set[str]]:
    """Return `(primary_declared_sha, all_declared_shas)` for a cohort candidate."""
    s_obj = cd.get("structure") if isinstance(cd.get("structure"), Mapping) else {}
    el = cd.get("evaluation_lineage") if isinstance(cd.get("evaluation_lineage"), Mapping) else {}
    ordered: list[str] = []
    for raw in (
        s_obj.get("sha256"),
        cd.get("structure_sha256"),
        s_obj.get("post_relax_structure_sha256"),
        el.get("annotated_structure_sha256"),
        el.get("raw_structure_sha256"),
        el.get("conformer_structure_sha256"),
        el.get("post_relax_structure_sha256"),
    ):
        if _is_hex_sha256(raw):
            low = str(raw).lower()
            if low not in ordered:
                ordered.append(low)
    for cm in cd.get("conformer_members") or ():
        if isinstance(cm, Mapping):
            for raw in (
                cm.get("conformer_structure_sha256"),
                (cm.get("structure") or {}).get("sha256") if isinstance(cm.get("structure"), Mapping) else None,
            ):
                if _is_hex_sha256(raw):
                    low = str(raw).lower()
                    if low not in ordered:
                        ordered.append(low)
    primary = ordered[0] if ordered else None
    return primary, set(ordered)


def _coordinate_members(candidates):
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        members = [m for m in candidate.get("conformer_members", ()) if isinstance(m, Mapping)]
        if not members:
            yield candidate
            continue
        parent = dict(candidate)
        parent.pop("conformer_members", None)
        parent_sha, _ = _candidate_declared_shas(parent)
        if parent_sha and not any(m.get("conformer_structure_sha256") == parent_sha for m in members):
            yield parent
        for member in members:
            if member.get("evaluation_id") == parent.get("evaluation_id"):
                yield {**parent, **member}
            else:
                shared = {k: parent[k] for k in ("candidate_id", "chemistry", "closure_endpoints", "chain_mapping")
                          if k in parent}
                yield {**shared, **member}


def _resolve_closure_requirement(
    capability: str,
    target_intent: Mapping[str, Any],
    criteria_intent: Mapping[str, Any],
    matched_cand: Mapping[str, Any] | None,
    boltz_preflight: Mapping[str, Any] | None,
    *, chain_id: str | None = None,
) -> tuple[str, bool]:
    """Resolve `(chemistry_label, cyclic_closure_required)` without falsely defaulting linear proteins to cyclic.

    Only enforces cyclic closure when explicitly required by evaluation criteria, TargetSpec,
    candidate declaration, Boltz cyclic parse graph, or an explicitly cyclic/macrocycle method contract.
    """
    cand_chem = None
    cand_topo_cyclic = None
    if isinstance(matched_cand, Mapping):
        cand_chem = handoff_adapters.extract_chemistry_kind(matched_cand.get("chemistry"))
        topo = matched_cand.get("topology_evidence")
        if isinstance(topo, Mapping):
            icr = topo.get("input_closure_requirement")
            if isinstance(icr, Mapping):
                if isinstance(icr.get("cyclic_requested"), bool):
                    cand_topo_cyclic = icr["cyclic_requested"]
                if not cand_chem:
                    cand_chem = handoff_adapters.extract_chemistry_kind(icr.get("chemistry"))

    crit_chem = criteria_intent.get("chemistry")
    crit_closure_req = criteria_intent.get("closure_required")
    targ_chem = target_intent.get("chemistry")
    targ_cyclic = bool(target_intent.get("cyclic_requested"))

    # 1. Explicit evaluation_criteria closure_required boolean takes priority when set
    if crit_closure_req is True:
        chem = next(
            (c for c in (crit_chem, cand_chem, targ_chem) if c and c.lower() not in _NON_CYCLIC_CHEMISTRIES),
            "head_to_tail_amide",
        )
        return str(chem), True
    if crit_closure_req is False:
        preserved = next((c.strip() for c in (cand_chem, crit_chem, targ_chem) if isinstance(c, str) and c.strip()), "linear")
        return preserved, False

    # 2. Explicit chemistry declarations on candidate / criteria / TargetSpec
    # Preserve producer intent verbatim (e.g. Rosetta@3 "complex") instead of rewriting it into "linear".
    for explicit in (cand_chem, crit_chem, targ_chem):
        if isinstance(explicit, str) and explicit.strip():
            low = explicit.strip().lower()
            if low in _NON_CYCLIC_CHEMISTRIES:
                return explicit.strip(), False
            return explicit.strip(), True

    if cand_topo_cyclic is True or targ_cyclic:
        return "head_to_tail_amide", True
    if cand_topo_cyclic is False:
        return "linear", False

    # 3. Boltz preflight explicit cyclic declaration
    if isinstance(boltz_preflight, Mapping):
        exp_chains = boltz_preflight.get("expected_chains")
        if chain_id and isinstance(exp_chains, Mapping):
            declared = exp_chains.get(chain_id)
            if isinstance(declared, Mapping):
                if declared.get("cyclic") or declared.get("cyclic_period"):
                    return "head_to_tail_amide", True
                if declared.get("cyclic") is False:
                    return "linear", False
        # Explicit endpoint pairs apply only to the chain carrying both endpoints.
        for bond in boltz_preflight.get("expected_bonds") or ():
            if not isinstance(bond, Mapping):
                continue
            ends = (bond.get("atom1"), bond.get("atom2"))
            if chain_id and all(isinstance(e, (list, tuple)) and e and e[0] == chain_id for e in ends):
                return str(bond.get("kind") or "head_to_tail_amide"), True

    # Known method contracts can supply a legacy candidate default.
    cap_base = str(capability or "").split("@")[0].strip().lower()
    if cap_base in _CYCLIC_CAPABILITY_BASES:
        return "head_to_tail_amide", True

    # 5. Ordinary linear proteins omitting optional chemistry NEVER default to cyclic closure checks
    return "linear", False


def _resolve_nucleic_topology_evidence(
    parent_struct: sm.ParsedStructure,
    parent_chain: sm.ChainRecord,
    *,
    target_spec_doc: Mapping[str, Any] | None = None,
    criteria_doc: Mapping[str, Any] | None = None,
) -> bool | None:
    """Resolve nucleic-acid topology (`True`=cyclic, `False`=linear, `None`=unestablished) strictly from bound evidence.

    Never trusts an uncorroborated candidate `chemistry` string (including peptide amide/disulfide/lactam
    labels), and never treats `"chemistry": "linear"` alone as proof of linear topology — `"linear"` in
    existing contracts only means no closure check was claimed.
    """
    coord_cyclic = False
    if len(parent_chain.residues) >= 2:
        first_res = parent_chain.residues[0]
        last_res = parent_chain.residues[-1]
        ends_set = {first_res.index, last_res.index}
        for conn in parent_struct.struct_conns:
            if not conn.covalent:
                continue
            p1 = conn.resolve_partner(1, (parent_chain,))
            p2 = conn.resolve_partner(2, (parent_chain,))
            if p1 is not None and p2 is not None and {p1[0].index, p2[0].index} == ends_set:
                coord_cyclic = True
                break

    spec_cyclic: bool | None = None
    def _read_explicit_topology(obj: Any) -> bool | None:
        if not isinstance(obj, Mapping):
            return None
        if isinstance(obj.get("cyclic"), bool):
            return obj["cyclic"]
        topo = str(obj.get("topology") or "").strip().lower()
        if topo in ("cyclic", "circular"):
            return True
        if topo in ("linear", "acyclic"):
            return False
        return None

    if isinstance(target_spec_doc, Mapping):
        entities = target_spec_doc.get("entities") or ()
        matched_entity = next(
            (e for e in entities if isinstance(e, Mapping) and str(e.get("chain") or "").strip() == parent_chain.chain_id),
            None,
        )
        if matched_entity is not None:
            spec_cyclic = _read_explicit_topology(matched_entity)
        if spec_cyclic is None:
            spec_cyclic = _read_explicit_topology(target_spec_doc.get("design_constraints"))
    if spec_cyclic is None and isinstance(criteria_doc, Mapping):
        dims = criteria_doc.get("dimensions")
        geom = dims.get("geometry") if isinstance(dims, Mapping) else None
        spec_cyclic = _read_explicit_topology(geom)

    if coord_cyclic and spec_cyclic is False:
        return None
    if coord_cyclic:
        return True
    return spec_cyclic


def _validate_boltz_preflight_self_consistency(
    boltz_preflight: Mapping[str, Any] | None,
    parsed: sm.ParsedStructure,
    *,
    cyclic_required: bool,
    chemistry_label: str = "",
    ligand_chain_id: str | None = None,
) -> list[str]:
    """Cross-check Boltz@5 parse verification receipt for internal self-consistency AND coordinate agreement.

    Distinguishes cyclization mechanisms:
    - Head-to-tail cyclic peptides (`head_to_tail_amide`) use Boltz-2's `cyclic: true` / `cyclic_period == N`:
      when the corresponding peptide chain in `parsed_chains` has `cyclic_period > 0` matching its length,
      `parsed_bonds == []` is permitted (and Layer 3 independently verifies output coordinate closure).
    - Non-head-to-tail cyclic chemistries requiring explicit bond constraints (e.g. `disulfide`,
      `sidechain_lactam`, `thioether`) OR `cyclic_period == 0` strictly require non-empty `parsed_bonds`.
    """
    if not isinstance(boltz_preflight, Mapping):
        return []
    problems: list[str] = []
    if boltz_preflight.get("parse_graph_confirmed") is not True:
        problems.append("parse_graph_confirmed_not_true")
    if boltz_preflight.get("parser_pin_matched") is False:
        problems.append("parser_pin_mismatch")
    if boltz_preflight.get("same_sequence_entity_collision") is True:
        problems.append("same_sequence_entity_collision")
    raw_issues = [str(x) for x in (boltz_preflight.get("issues") or ()) if str(x).strip()]
    if raw_issues:
        problems.append(f"reported_issues({'; '.join(raw_issues[:3])})")

    parsed_chains = boltz_preflight.get("parsed_chains")
    parsed_bonds = boltz_preflight.get("parsed_bonds")
    exp_chains = boltz_preflight.get("expected_chains")
    exp_bonds = boltz_preflight.get("expected_bonds")

    if not isinstance(parsed_chains, list) or len(parsed_chains) == 0:
        problems.append("boltz_parsed_chains_empty")
    else:
        valid_chain_entries = [
            c for c in parsed_chains
            if (isinstance(c, Mapping) and str(c.get("name") or "").strip())
            or (isinstance(c, str) and c.strip())
        ]
        if not valid_chain_entries:
            problems.append("boltz_parsed_chains_empty")

    # Cross-check expected_chains cyclic_period against parsed_chains
    p_by_name: dict[str, Mapping[str, Any]] = {}
    if isinstance(parsed_chains, list):
        p_by_name = {
            str(c["name"]).strip(): c
            for c in parsed_chains
            if isinstance(c, Mapping) and str(c.get("name") or "").strip()
        }
    if isinstance(exp_chains, Mapping) and isinstance(parsed_chains, list):
        for cname, ec in exp_chains.items():
            if not isinstance(ec, Mapping):
                continue
            pc = p_by_name.get(str(cname).strip())
            if pc is None:
                problems.append(f"boltz_expected_chain_missing({cname})")
                continue
            exp_cp = int(ec.get("cyclic_period") or 0)
            obs_cp = int(pc.get("cyclic_period") or 0)
            if exp_cp > 0 and obs_cp != exp_cp:
                problems.append(f"boltz_cyclic_period_mismatch(chain={cname}, expected={exp_cp}, parsed={obs_cp})")

    # Cross-check parsed_chains residue identities AND cyclic_period lengths against actual output coordinates!
    valid_cyclic_period_chains: set[str] = set()
    if isinstance(parsed_chains, list) and parsed.chains:
        only_coord_ch = next(iter(parsed.chains.values())) if len(parsed.chains) == 1 else None
        for pc in parsed_chains:
            if not isinstance(pc, Mapping):
                continue
            cname = str(pc.get("name") or "").strip()
            rec_res = pc.get("residues")
            obs_cp = int(pc.get("cyclic_period") or 0)
            coord_ch = parsed.chain(cname) if cname else None
            if coord_ch is None and len(parsed_chains) == 1 and only_coord_ch is not None:
                coord_ch = only_coord_ch
            if obs_cp > 0:
                res_len_ok = True
                coord_len_ok = True
                if isinstance(rec_res, list) and rec_res and obs_cp != len(rec_res):
                    res_len_ok = False
                    problems.append(
                        f"boltz_cyclic_period_length_mismatch(chain={cname}, cyclic_period={obs_cp}, residues={len(rec_res)})"
                    )
                if coord_ch is not None and obs_cp != coord_ch.length:
                    coord_len_ok = False
                    problems.append(
                        f"boltz_cyclic_period_coord_length_mismatch(chain={cname}, cyclic_period={obs_cp}, coords={coord_ch.length})"
                    )
                if res_len_ok and coord_len_ok and (coord_ch is not None or (isinstance(rec_res, list) and len(rec_res) > 0)):
                    valid_cyclic_period_chains.add(cname)

            if not cname or not isinstance(rec_res, list) or not rec_res:
                continue
            if coord_ch is None:
                problems.append(f"boltz_parsed_chain_absent_in_coords(chain={cname})")
                continue
            exp_comps = [_norm_comp_id(x) for x in rec_res]
            obs_comps = [_norm_comp_id(r.comp_id) for r in coord_ch.residues]
            if len(exp_comps) != len(obs_comps):
                problems.append(
                    f"boltz_chain_length_conflict(chain={cname}, receipt={len(exp_comps)}, coords={len(obs_comps)})"
                )
                continue
            mismatches = [
                (pos, ec, oc)
                for pos, (ec, oc) in enumerate(zip(exp_comps, obs_comps), start=1)
                if ec != oc
            ]
            if mismatches:
                sample = ", ".join(f"{pos}:{ec}!={oc}" for pos, ec, oc in mismatches[:4])
                problems.append(
                    f"boltz_receipt_coordinate_residue_conflict(chain={cname}, {len(mismatches)}/{len(exp_comps)}: {sample})"
                )

    # Cyclization-mechanism check on `parsed_bonds` vs `cyclic_period`:
    expected_for_chain = (exp_chains or {}).get(ligand_chain_id, {}) if isinstance(exp_chains, Mapping) else {}
    parsed_for_chain = p_by_name.get(ligand_chain_id, {})
    chain_bonds = []
    for bond in exp_bonds or ():
        ends = (bond.get("atom1"), bond.get("atom2")) if isinstance(bond, Mapping) else ()
        if ends and all(isinstance(ep, (list, tuple)) and ep and ep[0] == ligand_chain_id for ep in ends):
            chain_bonds.append(bond)
    needs_constraint = (cyclic_required or expected_for_chain.get("cyclic") or expected_for_chain.get("cyclic_period")
                        or parsed_for_chain.get("cyclic_period") or chain_bonds)
    if needs_constraint:
        head_tail = str(chemistry_label or "").lower() in ("", "head_to_tail_amide", "head_to_tail")
        head_tail = head_tail and all(b.get("kind") in ("head_to_tail_amide", "head_to_tail") for b in chain_bonds)
        native_period = head_tail and ligand_chain_id in valid_cyclic_period_chains
        parsed_chain_bond = any(isinstance(b, list) and len(b) == 2 and
                                all(isinstance(ep, list) and ep and ep[0] == ligand_chain_id for ep in b)
                                for b in (parsed_bonds or ()))
        if not native_period and not parsed_chain_bond:
            problems.append("boltz_cyclic_bonds_empty")

    # Cross-check parsed_bonds endpoint residue identities against actual coordinates!
    if isinstance(parsed_bonds, list) and parsed.chains:
        only_coord_ch = next(iter(parsed.chains.values())) if len(parsed.chains) == 1 else None
        for b in parsed_bonds:
            if not isinstance(b, list) or len(b) != 2:
                continue
            for ep in b:
                if not isinstance(ep, list) or len(ep) < 3:
                    continue
                b_ch = str(ep[0] or "").strip()
                try:
                    b_pos = int(ep[1])
                except (TypeError, ValueError):
                    continue
                b_comp = _norm_comp_id(ep[2])
                coord_ch = parsed.chain(b_ch)
                if coord_ch is None and only_coord_ch is not None:
                    coord_ch = only_coord_ch
                if coord_ch is None or not (1 <= b_pos <= coord_ch.length):
                    problems.append(f"boltz_bond_endpoint_out_of_range({b_ch}:{b_pos})")
                    continue
                obs_comp = _norm_comp_id(coord_ch.residues[b_pos - 1].comp_id)
                if b_comp and obs_comp and b_comp != obs_comp:
                    problems.append(
                        f"boltz_bond_residue_conflict({b_ch}:{b_pos} receipt={b_comp} != coords={obs_comp})"
                    )

    return problems


def _collect_layer2_model_actual_read(
    staged_files: Mapping[str, tuple[Path, str]],
    staged_docs: Mapping[str, Mapping[str, Any]],
    cohort: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Inspect model-read telemetry from staged outputs:
    - Boltz@5 preflight (`boltz-parse-verification.json`)
    - AF3 actual `modelSeeds`, templates, unique `(seed, sample)` conformer dedup
    - MSA actual read counts (`n_msa`, `msa_depth`, `use_template`)
    """
    layer2: dict[str, Any] = {
        "boltz_preflight": None,
        "af3_sampling": None,
        "msa_actual_read": None,
    }
    # 1. Boltz@5 parse preflight (`boltz-parse-verification.json`)
    for name, (fpath, sha) in staged_files.items():
        if name.endswith("boltz-parse-verification.json"):
            doc = staged_docs.get(name) or _safe_load_json_file(fpath)
            if isinstance(doc, Mapping):
                pgc = doc.get("parse_graph_confirmed")
                if pgc is None:
                    pgc = doc.get("verified", doc.get("ok"))
                parsed_chains = doc.get("parsed_chains")
                parsed_bonds = doc.get("parsed_bonds")
                explicit_bonds = doc.get("expected_bonds", doc.get("explicit_bonds"))
                issues = list(doc.get("issues") or ())
                parsed_chain_names: list[str] = []
                cyclic_periods_by_chain: dict[str, int] = {}
                if isinstance(parsed_chains, list):
                    for item in parsed_chains:
                        if isinstance(item, Mapping) and item.get("name"):
                            cname = str(item["name"])
                            parsed_chain_names.append(cname)
                            if item.get("cyclic_period") is not None:
                                try:
                                    cyclic_periods_by_chain[cname] = int(item["cyclic_period"])
                                except (TypeError, ValueError):
                                    pass
                        elif isinstance(item, str) and item.strip():
                            parsed_chain_names.append(item.strip())
                top_cyclic_period = doc.get("cyclic_period")
                if top_cyclic_period is None and cyclic_periods_by_chain:
                    non_zero = [v for v in cyclic_periods_by_chain.values() if v > 0]
                    top_cyclic_period = non_zero[0] if non_zero else 0
                layer2["boltz_preflight"] = {
                    "schema": doc.get("schema"),
                    "file": name,
                    "sha256": sha,
                    "parse_graph_confirmed": bool(pgc) if pgc is not None else None,
                    "verified": bool(pgc) if pgc is not None else None,
                    "parser_pin_matched": doc.get("parser_pin_matched"),
                    "same_sequence_entity_collision": doc.get("same_sequence_entity_collision"),
                    "parsed_chains": parsed_chains,
                    "parsed_chain_names": parsed_chain_names,
                    "parsed_bonds": parsed_bonds,
                    "expected_chains": doc.get("expected_chains"),
                    "expected_bonds": explicit_bonds,
                    "explicit_bonds": explicit_bonds,
                    "proxy_substitutions": doc.get("proxy_substitutions"),
                    "cyclic_period": top_cyclic_period,
                    "cyclic_periods_by_chain": cyclic_periods_by_chain,
                    "issues": issues,
                }
        elif name.endswith(("inference.json", "search.json")):
            doc = _safe_load_json_file(fpath)
            if doc:
                # MSA telemetry
                if any(k in doc for k in ("n_msa", "msa_depth", "msa_sequences", "template_count", "use_template")):
                    layer2["msa_actual_read"] = {
                        "file": name,
                        "sha256": sha,
                        "n_msa": doc.get("n_msa", doc.get("msa_depth", doc.get("msa_sequences"))),
                        "template_count": doc.get("template_count", doc.get("templates_used")),
                        "use_template": doc.get("use_template"),
                    }
                # AF3 actual seeds / templates
                if any(k in doc for k in ("modelSeeds", "model_seeds", "seeds", "num_samples", "samples")):
                    layer2["af3_sampling"] = {
                        "file": name,
                        "sha256": sha,
                        "model_seeds": doc.get("modelSeeds", doc.get("model_seeds", doc.get("seeds"))),
                        "templates_used": doc.get("templates_used", doc.get("template_count")),
                    }

    # 2. Unique (seed, sample) conformer deduplication across staged structure files
    conformer_hashes: dict[str, list[str]] = {}
    for name, (fpath, sha) in sorted(staged_files.items()):
        low = name.lower()
        if low.endswith((".cif", ".pdb")) and ("seed" in low or "sample" in low or low.startswith("structures/")):
            conformer_hashes.setdefault(sha, []).append(name)
    if conformer_hashes:
        total_files = sum(len(v) for v in conformer_hashes.values())
        unique_conformers = len(conformer_hashes)
        duplicates = {sha: names for sha, names in conformer_hashes.items() if len(names) > 1}
        af3_info = dict(layer2["af3_sampling"] or {})
        af3_info.update({
            "conformer_file_count": total_files,
            "unique_conformer_count": unique_conformers,
            "duplicate_conformer_groups": [
                {"sha256": sha, "files": names} for sha, names in sorted(duplicates.items())
            ],
        })
        layer2["af3_sampling"] = af3_info

    # Check embedded chemical_identity / model_identity in cohort doc as supplemental layer-2 signal
    if isinstance(cohort, Mapping):
        produced_by = cohort.get("produced_by")
        if isinstance(produced_by, Mapping):
            layer2["produced_by_summary"] = {
                "capability": produced_by.get("capability"),
                "env_id": produced_by.get("env_id"),
                "randomness": produced_by.get("randomness"),
            }
    return layer2


def _previous_scope_corrections(conn, assets, run_id, job_id, structures, rows):
    if not conn or not consumption_gate._has_table(conn, "p0_sci_verification_receipts"):
        return
    previous = conn.execute(
        "SELECT receipt_artifact_ref, receipt_sha256 FROM p0_sci_verification_receipts WHERE run_id=? AND job_id=?",
        (run_id, job_id),
    ).fetchone()
    if not previous or not previous[0]:
        return
    try:
        old = json.loads(assets.read_bytes(previous[0], expected_sha256=previous[1]))
    except (GxError, OSError, ValueError):
        # Unavailable historical bytes cannot support a correction.
        return
    if (not isinstance(old, Mapping) or old.get("scope_verifier_version") or old.get("operator_version") != sm.OPERATOR_VERSION
            or old.get("run_id") != run_id or old.get("job_id") != job_id):
        return
    old_structures = {s["sha256"]: s for s in (old.get("layer3_coordinate_recomputation") or {}).get("structures", ())}
    now = {s["sha256"]: s for s in structures}
    def key(row):
        return tuple(row.get(k) for k in ("structure_sha256", "output_name", "member_id",
                                          "criteria_sha256", "downstream_purpose"))
    old_rows = {key(row): row for row in old.get("consumption_eligibility", ())}
    for row in rows:
        prior = old_rows.get(key(row))
        if not prior or prior["eligibility_status"] != "INELIGIBLE_REJECTED":
            continue
        sha = row["structure_sha256"]
        old_s, new_s = old_structures.get(sha, {}), now.get(sha, {})
        reason = prior.get("reason", "")
        if (new_s.get("evaluated_role") == "target" and new_s.get("cyclic_required") is False
                and old_s.get("ligand_chain") == new_s.get("receptor_chain") and old_s.get("cyclic_required")
                and (old_s.get("closure") or {}).get("verdict") == "FAIL"
                and all(r in {"missing_required_struct_conn", "residual_oxt_present"} or r.startswith("closure_bond_out_of_range(")
                        for r in reason.split("; "))):
            correction = "old_closure_check_applied_to_linear_target"
        elif (reason == "missing_required_struct_conn" and (new_s.get("closure") or {}).get("verdict") == "PASS"
                and (new_s.get("closure") or {}).get("struct_conn_required") is False):
            correction = "geometry_use_does_not_require_original_connection_table"
        else:
            continue
        row["scope_correction"] = {"prior_receipt_sha256": previous[1], "prior_receipt_ref": previous[0],
                                   "basis": correction, "prior_reason": reason, "verifier_version": "gx.scoped_structure/1"}


def verify_staged_job_outputs(
    *,
    conn: sqlite3.Connection | None,
    run_id: str,
    job_id: str,
    capability: str,
    admission: Mapping[str, Any] | None,
    staged_files: Mapping[str, tuple[Path, str]],
    staged_docs: Mapping[str, Mapping[str, Any]],
    bound_outputs: Mapping[str, Mapping[str, Any]] | None = None,
    explicit_reference_structure: Path | None = None,
    explicit_target_spec: Mapping[str, Any] | None = None,
    explicit_criteria: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run three-layer scientific verification strictly OUTSIDE SQLite write transactions.

    Parameters
    ----------
    staged_files : mapping from output_name -> (finalized_staged_path, sha256)
    staged_docs  : mapping from output_name -> parsed JSON document (e.g. `candidate-cohort.json`)
    """
    if conn is not None and conn.in_transaction:
        raise RuntimeError("Scientific verification and coordinate recomputation MUST run outside SQLite write transactions")

    # ── Layer 1: Frozen Intent ──────────────────────────────────────────────────
    assets = ArtifactService(conn) if conn is not None else None
    input_pins: dict[str, dict[str, Any]] = {}
    if isinstance(admission, Mapping):
        for inp in admission.get("inputs") or ():
            if isinstance(inp, Mapping) and inp.get("role"):
                input_pins[str(inp["role"])] = dict(inp)

    target_spec_doc: Mapping[str, Any] | None = explicit_target_spec
    criteria_doc: Mapping[str, Any] | None = explicit_criteria
    ref_struct_parsed: sm.ParsedStructure | None = None
    ref_struct_sha: str | None = None

    if target_spec_doc is None and assets is not None and "target_spec" in input_pins:
        try:
            ts_pin = input_pins["target_spec"]
            target_spec_doc = json.loads(assets.read_bytes(ts_pin["artifact_ref"], expected_sha256=ts_pin["sha256"]))
        except Exception:
            target_spec_doc = None

    # Preparation publishes its TargetSpec in the same batch as the coordinates.
    # Bind that declaration to the bytes it describes, even before publication.
    struct_outputs = []
    output_target_specs: dict[str, dict[str, Mapping[str, Any]]] = {}
    cohort_names: dict[str, str] = {}
    loaded_docs = dict(staged_docs)
    for name in sorted(staged_files.keys() | loaded_docs.keys()):
        if name in staged_files:
            path, sha = staged_files[name]
        else:
            path, sha = None, ids.sha256_of_obj(loaded_docs[name])
        binding = (bound_outputs or {}).get(name, {})
        kind = binding.get("kind")
        if path is not None and _coordinate_output(name, kind):
            struct_outputs.append((name, path, sha))
        # Admission/2 attaches the frozen OutputDecl. Older Jobs still carry
        # the kind collected from the exact, hash-pinned producer manifest.
        untyped = kind in (None, "", "job_output_file")
        if untyped:
            if name not in loaded_docs and not name.lower().endswith(".json"):
                continue
        elif kind not in ("gx_target_spec", "gx_candidate_cohort", "candidate_cohort"):
            continue
        doc = loaded_docs.get(name)
        if doc is None and path is not None:
            doc = _safe_load_json_file(path)
        if not isinstance(doc, Mapping):
            continue
        loaded_docs[name] = doc
        schema_id = str(doc.get("schema") or "")
        if schema_id.startswith("gx.candidate_cohort/") and (untyped or kind in ("gx_candidate_cohort", "candidate_cohort")):
            cohort_names[sha] = name
        if (untyped or kind == "gx_target_spec") and schema_id.startswith("gx.target_spec/"):
            structure = doc.get("structure")
            if isinstance(structure, Mapping) and _is_hex_sha256(structure.get("sha256")):
                output_target_specs.setdefault(structure["sha256"].lower(), {})[sha] = doc

    all_staged_struct_shas = {str(sha).lower() for _, _, sha in struct_outputs}
    output_target_specs = {sha: specs for sha, specs in output_target_specs.items() if sha in all_staged_struct_shas}
    emitted_target = bool(output_target_specs)
    published_spec_sha = None
    if target_spec_doc is None and len(output_target_specs) == 1:
        specs = next(iter(output_target_specs.values()))
        if len(specs) == 1:
            published_spec_sha, target_spec_doc = next(iter(specs.items()))

    if criteria_doc is None and assets is not None and "evaluation_criteria" in input_pins:
        try:
            ec_pin = input_pins["evaluation_criteria"]
            criteria_doc = json.loads(assets.read_bytes(ec_pin["artifact_ref"], expected_sha256=ec_pin["sha256"]))
        except Exception:
            criteria_doc = None
    if criteria_doc is None and not emitted_target and isinstance(target_spec_doc, Mapping) and isinstance(target_spec_doc.get("evaluation_criteria"), Mapping):
        criteria_doc = target_spec_doc["evaluation_criteria"]

    ref_coordinates = explicit_reference_structure
    if explicit_reference_structure is not None and explicit_reference_structure.is_file():
        ref_struct_sha = _sha256_file(explicit_reference_structure)
        try:
            ref_struct_parsed = sm.parse_structure_file(explicit_reference_structure)
        except Exception:
            ref_struct_parsed = None
    elif assets is not None:
        for role_name in ("structure", "reference_structure", "input_structure"):
            if role_name in input_pins:
                pin = input_pins[role_name]
                try:
                    raw_bytes = assets.read_bytes(pin["artifact_ref"], expected_sha256=pin["sha256"])
                    ref_struct_sha = pin["sha256"]
                    ref_coordinates = raw_bytes
                    ref_struct_parsed = sm.parse_structure_text(raw_bytes.decode("utf-8", errors="replace"))
                    break
                except Exception:
                    pass

    target_intent = _extract_target_intent(target_spec_doc)
    criteria_intent = _extract_criteria_intent(criteria_doc)

    # Load bound prepared target structure (e.g., prepared-target.cif) for unified residue resolution
    bound_target_struct: sm.ParsedStructure | None = None
    if assets is not None and conn is not None and isinstance(target_spec_doc, Mapping):
        ts_struct = target_spec_doc.get("structure")
        ts_sha_hint = str(ts_struct.get("sha256") or "").strip() if isinstance(ts_struct, Mapping) else ""
        if ts_sha_hint:
            try:
                trow = conn.execute(
                    """SELECT artifact_ref, sha256, rel_path FROM artifacts
                       WHERE run_id=? AND sha256=? AND published=1
                         AND (rel_path LIKE '%.cif' OR rel_path LIKE '%.pdb' OR kind='mmcif_structure')
                       ORDER BY rowid ASC LIMIT 1""",
                    (run_id, ts_sha_hint),
                ).fetchone()
                if trow:
                    tbytes = assets.read_bytes(trow[0], expected_sha256=trow[1])
                    bound_target_struct = sm.parse_structure_text(
                        tbytes.decode("utf-8", errors="replace"),
                        source_path=str(trow[2]),
                        strip_origin_sidechains=False,
                    )
            except Exception:
                bound_target_struct = None
    if bound_target_struct is None and ref_struct_parsed is not None:
        bound_target_struct = ref_struct_parsed

    # Resolve bound TargetSpec & EvaluationCriteria SHA-256 for Layer 1 and eligibility rows
    target_spec_sha_bound = (
        str(input_pins.get("target_spec", {}).get("sha256") or "").strip()
        or published_spec_sha
        or (str(target_spec_doc.get("target_spec_sha256") or "").strip() if isinstance(target_spec_doc, Mapping) else "")
        or None
    )
    criteria_sha_bound_default = str(input_pins.get("evaluation_criteria", {}).get("sha256") or "").strip()
    if not criteria_sha_bound_default and isinstance(explicit_criteria, Mapping):
        criteria_sha_bound_default = str(
            explicit_criteria.get("criteria_sha256")
            or explicit_criteria.get("evaluation_criteria_sha256")
            or ""
        ).strip()
        if not criteria_sha_bound_default:
            criteria_sha_bound_default = ids.sha256_of_obj(dict(explicit_criteria))
    if not criteria_sha_bound_default and isinstance(criteria_doc, Mapping):
        criteria_sha_bound_default = str(
            criteria_doc.get("criteria_sha256")
            or criteria_doc.get("evaluation_criteria_sha256")
            or ""
        ).strip()
        if not criteria_sha_bound_default:
            criteria_sha_bound_default = ids.sha256_of_obj(dict(criteria_doc))

    cohort_name = None
    if len(cohort_names) == 1:
        cohort_name = next(iter(cohort_names.values()))
    elif bound_outputs is None and "candidate-cohort.json" in loaded_docs:
        # Old untyped material may lack both the admitted role and a versioned schema.
        cohort_name = "candidate-cohort.json"
    cohort_doc_preview = loaded_docs.get(cohort_name)
    if not criteria_sha_bound_default and isinstance(cohort_doc_preview, Mapping):
        top_csha = str(
            cohort_doc_preview.get("evaluation_criteria_sha256")
            or cohort_doc_preview.get("criteria_sha256")
            or ""
        ).strip()
        if _is_hex_sha256(top_csha):
            criteria_sha_bound_default = top_csha.lower()

    layer1 = {
        "input_pins": {
            role: {"artifact_ref": pin.get("artifact_ref"), "sha256": pin.get("sha256")}
            for role, pin in sorted(input_pins.items())
        },
        "target_id": target_intent["target_id"],
        "cohort_output_name": cohort_name,
        **({"science_contract": admission["science_contract"]} if (admission or {}).get("science_contract") else {}),
        "target_spec_sha256": target_spec_sha_bound,
        "evaluation_criteria_sha256": criteria_sha_bound_default or None,
        "locked_receptor_chains": sorted(target_intent["locked_receptors"].keys()),
        "hotspot_count": len(target_intent["hotspots"]),
        "chemistry": criteria_intent["chemistry"] or target_intent["chemistry"],
        "bond_range_angstrom": list(criteria_intent["bond_range_angstrom"]) if criteria_intent["bond_range_angstrom"] else None,
        "min_hotspot_hits": criteria_intent["min_hotspot_hits"],
        "reference_structure_sha256": ref_struct_sha,
    }

    # ── Schema Validation (Draft 2020-12) ───────────────────────────────────────
    # Known native outputs of Rosetta@3, AP.Novo@4, and RFD4 undergo deterministic in-memory
    # view translation in `handoff_adapters` WITHOUT altering archived bytes or `science_io.schema.json`.
    schema_checks: list[dict[str, Any]] = []
    all_schema_errors: list[str] = []
    for name in sorted(staged_files.keys() | loaded_docs.keys()):
        kind = (bound_outputs or {}).get(name, {}).get("kind")
        if kind in _NON_STRUCTURAL_ARTIFACT_KINDS:
            continue
        doc = loaded_docs.get(name)
        if doc is None and name.lower().endswith(".json") and name in staged_files:
            doc = _safe_load_json_file(staged_files[name][0])
        if doc is None:
            continue
        doc_for_val, adapter_meta = handoff_adapters.adapt_output_document_for_validation(capability, name, doc)
        res = validate_science_io_document(doc_for_val)
        if res["checked"]:
            entry_chk = {"output_name": name, **res}
            if adapter_meta is not None:
                entry_chk["handoff_adapter"] = adapter_meta
            schema_checks.append(entry_chk)
            if not res["valid"]:
                all_schema_errors.extend(f"{name}: {e}" for e in res["errors"])

    _SETTLE_VERIFICATION_STATS["verified_jobs"] += 1
    _SETTLE_VERIFICATION_STATS["schema_docs_checked"] += len(schema_checks)

    schema_validation = {
        "valid": len(all_schema_errors) == 0,
        "checked_count": len(schema_checks),
        "checks": schema_checks,
        "errors": all_schema_errors[:30],
    }

    # ── Layer 2: Model Actual-Read Receipts ─────────────────────────────────────
    layer2 = _collect_layer2_model_actual_read(staged_files, loaded_docs, cohort_doc_preview)

    # ── Layer 3: Independent Coordinate Recomputation (`gx_struct_math`) ────────
    cohort_doc = cohort_doc_preview

    # Build lookup of candidate verdicts/metadata strictly by declared structure SHA & explicit filename
    cand_by_sha: dict[str, list[dict[str, Any]]] = {}
    cand_by_basename: dict[str, list[dict[str, Any]]] = {}
    cand_list: list[dict[str, Any]] = []
    if isinstance(cohort_doc, Mapping):
        for idx, c in enumerate(_coordinate_members(cohort_doc.get("candidates") or ())):
            if not isinstance(c, Mapping):
                continue
            cd = dict(c)
            cd.setdefault("_index", idx)
            primary_decl_sha, all_decl_shas = _candidate_declared_shas(cd)
            cd["_primary_declared_sha"] = primary_decl_sha
            cd["_all_declared_shas"] = all_decl_shas
            s_obj = cd.get("structure") if isinstance(cd.get("structure"), Mapping) else {}
            bnames: set[str] = set()
            for pfield in (s_obj.get("path"), s_obj.get("artifact_ref"), cd.get("structure_path")):
                if isinstance(pfield, str) and pfield.strip():
                    bname = Path(pfield.strip()).name
                    if bname:
                        bnames.add(bname)
                        cand_by_basename.setdefault(bname, []).append(cd)
            cd["_basenames"] = bnames
            cand_list.append(cd)
            for dsha in sorted(all_decl_shas):
                cand_by_sha.setdefault(dsha, []).append(cd)

    matched_cand_indices: set[int] = set()
    ambiguous_indices: set[int] = set()
    sha_mismatched_cand_indices: set[int] = set()

    struct_reports: list[dict[str, Any]] = []
    eligibility_rows: list[dict[str, Any]] = []
    total_chiral_inversions = 0
    total_receptor_mutations = 0
    total_origin_unplaced_sc = 0
    cross_clash_range = [0, 0]

    from adapters.scientific.method_contracts import (COFOLD_RELEASES, CLOSURE_OBSERVATION, apply_project_bond,
                                                      closure_rule, member_entity_digest)
    binding = layer1.get("science_contract", {}).get("claim_bindings", {}).get("frozen_closure_geometry")
    subjects = None
    if binding and binding["reader"] == CLOSURE_OBSERVATION:
        subjects = binding.get("subjects")
        if subjects is None:
            from .v62_outputs import COHORT_KINDS, _cohort_subjects, _scope_matches
            # Earlier bind callers supplied just the method card. The signed execution
            # admission still names its cohort output ports before the worker is dispatched.
            declarations = admission.get("output_declarations", admission.get("outputs", ()))
            names = binding.get("cohort_outputs") or [
                d["name"] for d in declarations if d["kind"].removeprefix("file:") in COHORT_KINDS]
            subjects = [s for name in names if name in staged_files
                        for s in _cohort_subjects(loaded_docs.get(name), {"output_name": name, "sha256": staged_files[name][1]},
                                                  binding.get("chemistry"))
                        if _scope_matches(binding["scope"], s, binding.get("chemistry"))]
    subject_shas = None if subjects is None else {s["conformer_structure_sha256"] for s in subjects}
    candidate_geometry = criteria_intent
    frozen_bond = closure_rule(layer1, criteria_doc) if "science_contract" in layer1 or capability in COFOLD_RELEASES else {}
    if frozen_bond:
        candidate_geometry = dict(criteria_intent, chemistry="head_to_tail_amide", closure_required=True)
    bond_range = criteria_intent["bond_range_angstrom"]
    project_range = None
    if frozen_bond.get("operator") == "in":
        from .scientific_units import convert_value
        limits = frozen_bond.get("threshold")
        if isinstance(limits, (tuple, list)) and len(limits) == 2:
            converted = [convert_value(v, frozen_bond.get("unit"), "angstrom", quantity_kind="length") for v in limits]
            if None not in converted:
                project_range = tuple(map(float, converted))
    clash_cutoff = criteria_intent["clash_cutoff_angstrom"]
    contact_cutoff = criteria_intent["contact_cutoff_angstrom"]
    min_hs = criteria_intent["min_hotspot_hits"]
    chain_mapping = cohort_doc.get("chain_mapping") if isinstance(cohort_doc, Mapping) else None
    if chain_mapping is None and isinstance(cohort_doc, Mapping):
        sp = cohort_doc.get("scoring_protocol")
        if isinstance(sp, Mapping) and isinstance(sp.get("chain_mapping"), Mapping):
            sp_cm = sp["chain_mapping"]
            chain_mapping = {
                "receptor_chains": [sp_cm["target"]] if sp_cm.get("target") else [],
                "binder_chain": sp_cm.get("binder"),
            }

    boltz_preflight = layer2.get("boltz_preflight") if isinstance(layer2.get("boltz_preflight"), Mapping) else None

    for out_name, fpath, sha in struct_outputs:
        project_coordinate = bool(frozen_bond and (subject_shas is None or sha in subject_shas))
        _SETTLE_VERIFICATION_STATS["coordinate_files_scanned"] += 1
        sha_low = str(sha).lower()
        try:
            parsed = sm.parse_structure_file(fpath)
        except Exception as exc:
            struct_reports.append({
                "output_name": out_name,
                "sha256": sha,
                "parse_ok": False,
                "error": str(exc),
            })
            member_id = Path(out_name).stem
            for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                eligibility_rows.append({
                    "member_id": str(member_id),
                    "structure_sha256": sha,
                    "criteria_sha256": criteria_sha_bound_default,
                    "output_name": out_name,
                    "downstream_purpose": purpose,
                    "eligibility_status": "INELIGIBLE_UNASSESSED",
                    "reason": f"structure_parse_failed({exc})",
                    "missing_dimensions": ["structure_parse"],
                    "verified_dimensions": [],
                })
            continue

        if not parsed.chains:
            if parsed.has_located_non_water_heavy_atoms:
                located_heavy = sum(
                    1 for a in parsed.raw_atoms
                    if a.located and not a.is_hydrogen and a.comp_id.upper() not in ("HOH", "WAT", "DOD")
                )
                struct_reports.append({
                    "output_name": out_name,
                    "sha256": sha,
                    "parse_ok": True,
                    "coordinate_entities": "non_polymer_only",
                    "located_heavy_atom_count": located_heavy,
                })
                member_id = Path(out_name).stem
                for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                    eligibility_rows.append({
                        "member_id": str(member_id),
                        "structure_sha256": sha,
                        "criteria_sha256": criteria_sha_bound_default,
                        "output_name": out_name,
                        "downstream_purpose": purpose,
                        "eligibility_status": "INELIGIBLE_UNASSESSED",
                        "reason": "non_polymer_only_unassessed",
                        "missing_dimensions": ["polymer_geometry"],
                        "verified_dimensions": [],
                    })
                continue
            struct_reports.append({
                "output_name": out_name,
                "sha256": sha,
                "parse_ok": False,
                "error": "empty_structure_zero_atoms",
            })
            member_id = Path(out_name).stem
            for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                eligibility_rows.append({
                    "member_id": str(member_id),
                    "structure_sha256": sha,
                    "criteria_sha256": criteria_sha_bound_default,
                    "output_name": out_name,
                    "downstream_purpose": purpose,
                    "eligibility_status": "INELIGIBLE_REJECTED",
                    "reason": "empty_structure_zero_atoms",
                    "missing_dimensions": [],
                    "verified_dimensions": [],
                })
            continue

        out_basename = Path(out_name).name
        sha_hits = cand_by_sha.get(sha_low, [])
        matched_cand: dict[str, Any] | None = None
        if len(sha_hits) == 1:
            matched_cand = sha_hits[0]
        elif len(sha_hits) > 1:
            # Prefer the candidate whose declared basename also matches out_name
            named = [c for c in sha_hits if out_basename in c["_basenames"]]
            primary = [c for c in (named or sha_hits) if c["_primary_declared_sha"] == sha_low]
            candidates = primary or named or sha_hits
            if len(candidates) == 1:
                matched_cand = candidates[0]
            else:
                ambiguous_indices.update(c["_index"] for c in candidates)
        sha_mismatch_detail: dict[str, Any] | None = None
        if matched_cand is None and not sha_hits:
            by_name = cand_by_basename.get(out_basename, [])
            probe_cand: dict[str, Any] | None = None
            explicit_name_hit = False
            if len(by_name) == 1:
                probe_cand = by_name[0]
                explicit_name_hit = True
            elif len(cand_list) == 1:
                probe_cand = cand_list[0]
            if probe_cand is not None:
                decl_shas: set[str] = probe_cand.get("_all_declared_shas") or set()
                primary_decl = probe_cand.get("_primary_declared_sha")
                if decl_shas:
                    # Candidate explicitly declared structure_sha256 and it does NOT match actual file SHA!
                    # NEVER fallback-assign even when cohort has only 1 member; block ONLY this member directly.
                    other_file_matched = bool(decl_shas & all_staged_struct_shas)
                    if explicit_name_hit or not other_file_matched:
                        sha_mismatched_cand_indices.add(int(probe_cand["_index"]))
                        sha_mismatch_detail = {
                            "candidate_id": str(probe_cand.get("member_id") or probe_cand.get("candidate_id") or Path(out_name).stem),
                            "declared_structure_sha256": primary_decl or sorted(decl_shas)[0],
                            "actual_structure_sha256": sha_low,
                            "output_name": out_name,
                        }
                elif explicit_name_hit or len(struct_outputs) == 1:
                    matched_cand = probe_cand
        if matched_cand is not None:
            matched_cand_indices.add(int(matched_cand["_index"]))

        specs = output_target_specs.get(sha_low, {})
        ambiguous_target = len(specs) > 1
        object_target_doc = target_spec_doc
        if len(specs) == 1:
            object_target_doc = next(iter(specs.values()))
        elif ambiguous_target:
            object_target_doc = None
        object_target_intent = target_intent if object_target_doc is target_spec_doc else _extract_target_intent(object_target_doc)
        object_structure = (object_target_doc or {}).get("structure") or {}
        object_target_sha = object_structure.get("sha256") if isinstance(object_structure, Mapping) else None
        model_id = object_structure.get("model") if object_target_sha == sha_low else None
        if model_id is not None:
            parsed = parsed.select_model(model_id)
        cand_cm = (matched_cand.get("chain_mapping") if isinstance(matched_cand, Mapping) else None) or chain_mapping
        subject = matched_cand if sha_hits and matched_cand is not None else {}
        receptors, lig_id, _ = sm.resolve_chain_roles(
            parsed, receptor_chains=object_target_intent["target_chains"], binder_chains=object_target_intent["binder_chains"],
            chain_mapping=cand_cm, expected_ligand_sequence=subject.get("sequence"),
            cyclic=subject.get("chemistry") == "head_to_tail_amide",
        )
        rec_id = next(iter(receptors), None)

        # Receptor conservation check against TargetSpec locked sequences (fail-closed if required chain absent!).
        # When a model renames chains and declares an explicit chain_mapping (e.g. target A -> output B),
        # resolve the mapped output receptor chain instead of comparing against the designed binder chain.
        raw_tmap = (cand_cm or {}).get("target_chain_map") or (cand_cm or {}).get("source_to_output_chain")
        rec_chain_map = (
            {str(k).strip(): str(v).strip() for k, v in raw_tmap.items() if str(k).strip() and str(v).strip()}
            if isinstance(raw_tmap, Mapping) else {}
        )
        rec_report = None
        rec_mutations = 0
        missing_locked_receptors: list[str] = []
        if object_target_intent["locked_receptors"]:
            locked_items = sorted(object_target_intent["locked_receptors"].items())
            for lock_ch, lock_seq in locked_items:
                if lock_ch in rec_chain_map:
                    mapped_rec_id = rec_chain_map[lock_ch]
                elif lock_ch in receptors:
                    mapped_rec_id = lock_ch
                elif len(locked_items) == 1 and len(receptors) == 1 and (cand_cm or {}).get("receptor_chains"):
                    mapped_rec_id = receptors[0]
                else:
                    mapped_rec_id = lock_ch
                rec_ch = parsed.chain(mapped_rec_id)
                if rec_ch is None:
                    missing_locked_receptors.append(lock_ch)
                    rec_mutations += max(1, len(lock_seq))
                else:
                    rc_one = sm.check_receptor_conservation(rec_ch, expected_sequence=lock_seq)
                    if mapped_rec_id != lock_ch:
                        rc_one = {**rc_one, "source_chain_id": lock_ch, "output_chain_id": mapped_rec_id}
                    if rec_id == mapped_rec_id or rec_report is None:
                        rec_report = rc_one
                    rec_mutations += int(rc_one.get("mutation_count") or 0) + int(rc_one.get("length_difference") or 0)
            if missing_locked_receptors and rec_report is None:
                rec_report = {
                    "conserved": False,
                    "mutation_count": rec_mutations,
                    "missing_chains": missing_locked_receptors,
                }
            total_receptor_mutations += rec_mutations

        target_closures = {}
        for target_chain in object_target_intent["target_chains"]:
            source = bound_target_struct if object_target_doc is target_spec_doc else None
            if source is None and sha == object_target_sha:
                source = parsed
            if source is None or source.chain(target_chain) is None:
                continue
            declared = sm.check_specified_closure(source, target_chain, require_struct_conn=True)
            if declared.get("matching_original_struct_conn_count"):
                target_closures[target_chain] = sm.check_specified_closure(
                    parsed, target_chain, require_struct_conn=True
                )
                target_closure = target_closures[target_chain]
                if target_closure.get("verdict") == "PASS" and not target_closure.get("matching_original_struct_conn_count"):
                    target_closure.update(verdict="FAIL", struct_conn_ok=False, reason="missing_required_raw_struct_conn")

        # Determine whether cyclic closure is actually required for this structure
        if ambiguous_target:
            rec_id = lig_id = None
        target_only = bool(rec_id and not lig_id and sha == object_target_sha and matched_cand is None)
        if target_only:
            # Only a declaration on these receptor endpoints binds the receptor.
            # Design constraints in a preparation TargetSpec describe the future binder.
            cyclic_required = bool(target_closures)
            cand_chem_label = "head_to_tail_amide" if cyclic_required else "linear"
        else:
            cand_chem_label, cyclic_required = _resolve_closure_requirement(
                capability, object_target_intent, candidate_geometry if project_coordinate else criteria_intent,
                matched_cand, boltz_preflight, chain_id=lig_id
            )
        boltz_problems = _validate_boltz_preflight_self_consistency(
            boltz_preflight,
            parsed,
            cyclic_required=cyclic_required,
            chemistry_label=cand_chem_label,
            ligand_chain_id=lig_id,
        )
        boltz_preflight_failed = bool(boltz_problems)

        # Ligand (or single-chain linear protein) chirality, closure, masking, clashes & hotspots
        chirality_rep = None
        closure_rep = None
        clash_rep = None
        lig_summary = None
        chiral_inv = 0
        proxy_subs = 0
        origin_sc = 0
        valid_bb_frac = None
        valid_sc_frac = None

        # Pure prepared targets use every declared target chain. Actual complexes retain
        # the candidate's ligand mapping and its separate receptor-conservation checks.
        unresolved_targets = []
        evaluate_chains = []
        legacy_single_target = bool(rec_id and not lig_id and len(parsed.chains) == 1
                                    and not cyclic_required and not object_target_intent["binder_chains"])
        if target_only:
            for chain_id in object_target_intent["target_chains"]:
                chain = parsed.chain(chain_id)
                if chain is None:
                    unresolved_targets.append(chain_id)
                elif chain.chain_id not in evaluate_chains:
                    evaluate_chains.append(chain.chain_id)
        elif lig_id or legacy_single_target:
            evaluate_chains = [lig_id or rec_id]
        target_reports = {}
        for eval_chain_id in evaluate_chains:
            lig_ch = parsed.chain(eval_chain_id)
            assert lig_ch is not None
            valid_bb_frac = lig_ch.valid_backbone_fraction
            valid_sc_frac = lig_ch.valid_sidechain_atom_fraction
            origin_sc = lig_ch.origin_unplaced_sidechain_atoms
            total_origin_unplaced_sc += origin_sc

            # Find reference chain if reference structure is available
            ref_lig_ch = None
            if ref_struct_parsed is not None:
                if target_only:
                    ref_pick = eval_chain_id
                else:
                    ref_receptors, ref_lig_id, _ = sm.resolve_chain_roles(
                        ref_struct_parsed, receptor_chains=object_target_intent["target_chains"],
                        binder_chains=object_target_intent["binder_chains"],
                    )
                    ref_pick = next(iter(ref_receptors), None) if legacy_single_target else ref_lig_id
                if ref_pick:
                    cand_ref = ref_struct_parsed.chain(ref_pick)
                    if cand_ref is not None and cand_ref.length == lig_ch.length:
                        ref_lig_ch = cand_ref

            chirality_rep = sm.check_chirality(
                lig_ch,
                ref_chain=ref_lig_ch,
                declared_chiralities=None if target_only else object_target_intent["declared_chiralities"],
            )
            chiral_inv = int(chirality_rep["inverted_centers"])
            proxy_subs = int(chirality_rep["proxy_residue_substitution_count"])
            total_chiral_inversions += chiral_inv

            cand_ce = (
                matched_cand.get("closure_endpoints")
                if isinstance(matched_cand, Mapping) and isinstance(matched_cand.get("closure_endpoints"), Mapping)
                else {}
            )
            ep_a = cand_ce.get("endpoint_a") or cand_ce.get("a") or object_target_intent.get("endpoint_a")
            ep_b = cand_ce.get("endpoint_b") or cand_ce.get("b") or object_target_intent.get("endpoint_b")
            gdim = ((criteria_doc or {}).get("dimensions") or {}).get("geometry") or {}
            chain_cyclic = eval_chain_id in target_closures if target_only else cyclic_required
            require_conn_here = bool(chain_cyclic and (target_only or gdim.get("require_struct_conn")))
            assess_project = bool(project_coordinate and not target_only and chain_cyclic
                                  and cand_chem_label == "head_to_tail_amide")
            bound_construct_len: int | None = None
            bound_construct_seq: str | None = None
            if not target_only:
                if isinstance(matched_cand, Mapping):
                    member = matched_cand.get("member")
                    if isinstance(member, Mapping) and isinstance(member.get("monomers"), list) and len(member["monomers"]) >= 2:
                        bound_construct_len = len(member["monomers"])
                    elif isinstance(matched_cand.get("sequence"), str) and matched_cand["sequence"].strip():
                        bound_construct_seq = matched_cand["sequence"].strip()
                if bound_construct_len is None and bound_construct_seq is None and isinstance(object_target_doc, Mapping):
                    for ent in object_target_doc.get("entities") or ():
                        if (isinstance(ent, Mapping)
                                and str(ent.get("role") or "").lower() in ("binder", "design", "designed", "ligand", "ligand_protein")
                                and str(ent.get("chain") or "").strip() == eval_chain_id
                                and isinstance(ent.get("sequence"), str) and ent["sequence"].strip()):
                            bound_construct_seq = ent["sequence"].strip()
                            break
            closure_rep = sm.check_specified_closure(
                parsed,
                eval_chain_id,
                chemistry=str(cand_chem_label if chain_cyclic else "linear"),
                endpoint_a=None if target_only else ep_a,
                endpoint_b=None if target_only else ep_b,
                bond_range_angstrom=project_range if assess_project else bond_range,
                require_struct_conn=require_conn_here,
                resolved_measurement=assess_project,
                model_id=model_id,
                construct_length=bound_construct_len,
                construct_sequence=bound_construct_seq,
            )
            topology = (matched_cand or {}).get("topology_evidence") or {}
            raw_connectivity = topology.get("raw_model_connectivity") or {}
            annotation = topology.get("gx_added_annotation") or {}
            raw_sha = (raw_connectivity.get("raw_structure_sha256")
                       or ((matched_cand or {}).get("evaluation_lineage") or {}).get("raw_structure_sha256"))
            if annotation.get("appended") or (raw_sha and raw_sha != sha_low):
                raw_path = next((path for path, digest in staged_files.values() if digest == raw_sha), None)
                raw_reading = {}
                raw_structure = ref_struct_parsed if ref_struct_sha == raw_sha else None
                if raw_path and _sha256_file(raw_path) == raw_sha:
                    raw_structure = sm.parse_structure_file(raw_path)
                if raw_structure is not None:
                    raw_reading = sm.check_specified_closure(
                        raw_structure, eval_chain_id, chemistry=cand_chem_label,
                        endpoint_a=ep_a, endpoint_b=ep_b, bond_range_angstrom=bond_range, model_id=model_id,
                        require_struct_conn=True, construct_length=bound_construct_len, construct_sequence=bound_construct_seq,
                    )
                closure_rep["original_structure_sha256"] = raw_sha
                closure_rep["matching_original_struct_conn_count"] = raw_reading.get("matching_original_struct_conn_count", 0)
                if require_conn_here and closure_rep.get("struct_conn_ok") and not closure_rep["matching_original_struct_conn_count"]:
                    proven = raw_reading.get("struct_conn_ok")
                    closure_rep.update(verdict="FAIL" if proven is False else "UNASSESSED", struct_conn_ok=proven,
                                       reason="missing_required_raw_struct_conn")
            if assess_project:
                apply_project_bond(closure_rep, frozen_bond, project_range)
            if isinstance(closure_rep, dict) and not cyclic_required and cand_chem_label.lower() != "linear":
                closure_rep["producer_chemistry"] = cand_chem_label

            clash_rep = sm.check_clashes_and_hotspots(
                parsed,
                resolved_measurement=True,
                ligand_chain_id=eval_chain_id,
                receptor_chain_id=None if target_only or legacy_single_target else rec_id,
                receptor_chain_ids=() if target_only or legacy_single_target else receptors,
                hotspots=object_target_intent["hotspots"],
                closure=closure_rep,
                clash_cutoff_angstrom=clash_cutoff,
                hotspot_contact_cutoff_angstrom=contact_cutoff,
                min_hotspot_hits=min_hs,
                target_spec=object_target_doc,
                reference_structure=bound_target_struct,
            )
            for i, count in enumerate(clash_rep["cross_interface_severe_clash_count_range"]):
                cross_clash_range[i] += count
            lig_summary = {
                "chain_id": eval_chain_id,
                "polymer_type": lig_ch.polymer_type,
                "length": lig_ch.length,
                "sequence": lig_ch.sequence,
                "comp_ids": lig_ch.comp_ids,
                "terminal_auth_seq_ids": [lig_ch.residues[-1].auth_seq_id, lig_ch.residues[0].auth_seq_id],
                "valid_backbone_fraction": valid_bb_frac,
                "valid_sidechain_atom_fraction": valid_sc_frac,
                "origin_unplaced_sidechain_atoms": origin_sc,
                "occupancy_zero_backbone_atoms": lig_ch.occupancy_zero_backbone_atoms,
                "all_atom_assessable": lig_ch.all_atom_assessable,
                "has_non_backbone_sidechains": lig_ch.has_non_backbone_sidechains,
                "sidechain_completeness": lig_ch.sidechain_completeness,
                **({"sidechain_template_sha256": lig_ch.sidechain_template_sha256}
                   if lig_ch.sidechain_template_sha256 else {}),
                **({"unresolved_sidechain_components": list(lig_ch.unresolved_sidechain_components)}
                   if lig_ch.unresolved_sidechain_components else {}),
            }

            if target_only:
                target_reports[eval_chain_id] = {
                    "summary": lig_summary,
                    "closure": closure_rep,
                    "chirality": {k: v for k, v in chirality_rep.items() if k != "per_residue"},
                    "backbone_clashes": clash_rep["intra_ring_backbone_clash_count"],
                    "backbone_clash_range": clash_rep["intra_ring_backbone_clash_count_range"],
                }

        if len(target_reports) > 1:
            reports = list(target_reports.values())
            summaries = [r["summary"] for r in reports]
            valid_bb_frac = min(r["valid_backbone_fraction"] for r in summaries)
            fractions = [row["valid_sidechain_atom_fraction"] for row in summaries]
            valid_sc_frac = min(fractions) if None not in fractions else None
            origin_sc = sum(r["origin_unplaced_sidechain_atoms"] for r in summaries)
            lig_summary = {
                "all_atom_assessable": all(r["all_atom_assessable"] for r in summaries),
                "has_non_backbone_sidechains": all(
                    r.get("has_non_backbone_sidechains", r["all_atom_assessable"]) for r in summaries
                ),
                "sidechain_completeness": (
                    "BACKBONE_ONLY" if any(r.get("sidechain_completeness") == "BACKBONE_ONLY" for r in summaries)
                    else next((status for status in ("UNASSESSED", "PARTIAL")
                               if any(r.get("sidechain_completeness") == status for r in summaries)), "COMPLETE")
                ),
            }
            chiral_verdicts = [str((r["chirality"] or {}).get("verdict") or "UNASSESSED").upper() for r in reports]
            chiral_inv = sum(r["chirality"]["inverted_centers"] for r in reports)
            if "CONTRADICTED" in chiral_verdicts:
                agg_chiral_verdict = "CONTRADICTED"
            elif any(v == "UNASSESSED" for v in chiral_verdicts):
                agg_chiral_verdict = "UNASSESSED"
            elif chiral_verdicts and all(v == "NOT_APPLICABLE" for v in chiral_verdicts):
                agg_chiral_verdict = "NOT_APPLICABLE"
            elif chiral_verdicts and all(v in ("PASS", "NOT_APPLICABLE") for v in chiral_verdicts):
                agg_chiral_verdict = "PASS"
            else:
                agg_chiral_verdict = "UNASSESSED"
            chirality_rep = {
                "verdict": agg_chiral_verdict,
                **{key: sum(r["chirality"].get(key, 0) for r in reports)
                   for key in ("expected_centers", "evaluated_centers", "unassessed_centers",
                               "inverted_centers", "near_planar_centers", "missing_cb_centers",
                               "unmodeled_chiral_centers", "proxy_residue_substitution_count")},
            }
            proxy_subs = chirality_rep["proxy_residue_substitution_count"]
            low, high = map(sum, zip(*(r["backbone_clash_range"] for r in reports)))
            clash_rep = {"intra_ring_backbone_clash_count": low if low == high else None,
                         "intra_ring_backbone_clash_count_range": [low, high],
                         "backbone_clash_status": "FAIL" if low else ("UNASSESSED" if high else "PASS")}
            # Each measured connection belongs to its own target chain.
            closure_rep = None

        struct_reports.append({
            "output_name": out_name,
            "sha256": sha,
            "parse_ok": True,
            "model_selection": ({"source": "TargetSpec.structure.model", "model": model_id} if model_id is not None
                                else {"source": "_pdbx_nmr_representative.conformer_id", "model": parsed.representative_model_id}
                                if parsed.representative_model_id else None),
            "receptor_chain": rec_id,
            "ligand_chain": lig_id,
            **({"coordinate_chains": sorted(parsed.chains)} if not rec_id and not lig_id else {}),
            "cyclic_required": cyclic_required,
            "resolved_chemistry": cand_chem_label,
            "evaluated_role": "target" if target_only else "candidate" if lig_id else None,
            "topology_evidence": (matched_cand or {}).get("topology_evidence"),
            "target_closures": target_closures,
            "evaluated_target_chains": target_reports,
            "published_target_spec_sha256s": sorted(specs),
            "structure_sha_mismatch": sha_mismatch_detail,
            "boltz_self_consistency_issues": boltz_problems,
            "ligand_summary": lig_summary,
            "receptor_conservation": rec_report,
            "chirality": {k: v for k, v in chirality_rep.items() if k != "per_residue"} if chirality_rep else None,
            "closure": closure_rep,
            "clashes_and_hotspots": (
                {k: v for k, v in clash_rep.items() if k not in ("hotspot_details", "intra_ring_clashes")}
                if clash_rep
                else None
            ),
        })
        # The evaluated atoms and bonds under the selection just measured, digested once, so that a reader
        # compares this value instead of parsing the file again. A selection coordinate_facts cannot read stays
        # unknown, as it is for the readers that compare facts (v62_outputs._same_coordinate_instance).
        measured = struct_reports[-1]
        try:
            measured["conformer_digest"] = conformer.conformer_digest(
                conformer.coordinate_facts(Path(fpath).read_bytes(), **evaluated_selection(measured)))
            digest_ver = getattr(conformer, "DIGEST_VERSION", None)
            if digest_ver:
                measured["conformer_digest_version"] = digest_ver
        except (OSError, ValueError, RuntimeError, UnicodeError):
            measured["conformer_digest"] = None

        # Compute consumption eligibility for this exact (member_id, structure_sha256, downstream_purpose)
        if sha_mismatch_detail is not None:
            member_id = sha_mismatch_detail["candidate_id"]
        else:
            member_id = (
                (matched_cand.get("member_id") or matched_cand.get("candidate_id"))
                if isinstance(matched_cand, Mapping)
                else None
            ) or Path(out_name).stem
        verdicts = matched_cand.get("verdicts") if isinstance(matched_cand, Mapping) and isinstance(matched_cand.get("verdicts"), Mapping) else {}
        plugin_overall = str(verdicts.get("overall_verdict") or "").upper()
        chem_id = matched_cand.get("chemical_identity") if isinstance(matched_cand, Mapping) and isinstance(matched_cand.get("chemical_identity"), Mapping) else {}
        chem_proxy_fail = (
            chem_id.get("confirmed") is False
            or int(chem_id.get("proxy_substitution_count") or 0) > 0
            or chem_id.get("same_sequence_entity_collision") is True
        )

        # Determine purpose-aware fail-closed eligibility for general_downstream and backbone_downstream
        cand_lin = (
            matched_cand.get("evaluation_lineage")
            if isinstance(matched_cand, Mapping) and isinstance(matched_cand.get("evaluation_lineage"), Mapping)
            else {}
        )
        criteria_sha_bound = (
            str(
                cand_lin.get("evaluation_criteria_sha256")
                or (matched_cand.get("criteria_sha256") if isinstance(matched_cand, Mapping) else "")
                or layer1.get("evaluation_criteria_sha256")
                or ""
            ).strip()
        )
        closure_verdict = str((closure_rep or {}).get("verdict") or "").upper()
        closure_chem = str((closure_rep or {}).get("chemistry") or "").lower()
        closure_required = bool(cyclic_required and closure_rep is not None and closure_chem not in ("", "linear"))
        closure_failed = bool(closure_required and closure_verdict == "FAIL")
        closure_unassessed = bool(closure_required and closure_verdict == "UNASSESSED")
        target_closure_unassessed = any(item.get("verdict") == "UNASSESSED" for item in target_closures.values())
        bb_clash_failed = bool(clash_rep and clash_rep.get("backbone_clash_status") == "FAIL")
        lig_all_atom_ok = bool(lig_summary and lig_summary.get("all_atom_assessable") is True)
        lig_operational_sc_ok = bool(
            lig_summary and lig_summary.get("has_non_backbone_sidechains", lig_all_atom_ok) is True
        )
        chiral_verdict = str((chirality_rep or {}).get("verdict") or "").upper()
        missing_dims: list[str] = []
        verified_dims: list[str] = []
        if rec_report is not None and rec_mutations == 0:
            verified_dims.append("receptor_conservation")
        if chirality_rep is not None and chiral_verdict == "PASS":
            verified_dims.append("chirality")
        if closure_rep is not None and (closure_verdict == "PASS" or not closure_required):
            verified_dims.append("closure")
        if closure_required and closure_verdict == "PASS":
            verified_dims.append("measured_cyclic_geometry")
            if closure_rep.get("matching_original_struct_conn_count"):
                verified_dims.append("original_covalent_connectivity")
        if lig_all_atom_ok:
            verified_dims.append("all_atom_sidechains")
        if schema_validation["valid"]:
            verified_dims.append("schema_validation")
        else:
            missing_dims.append("schema_validation")
        if unresolved_targets:
            missing_dims.append("declared_target_chains")
        elif not evaluate_chains and not ambiguous_target:
            missing_dims.append("ligand_chain_unresolved")
        if closure_unassessed or target_closure_unassessed:
            missing_dims.append("closure_endpoints")
        if lig_summary is not None and not lig_operational_sc_ok:
            missing_dims.append("all_atom_sidechains")

        if (
            sha_mismatch_detail is not None
            or chiral_verdict == "CONTRADICTED"
            or rec_mutations > 0
            or proxy_subs > 0
            or chem_proxy_fail
            or boltz_preflight_failed
        ):
            reasons = []
            if sha_mismatch_detail is not None:
                reasons.append(
                    f"declared_structure_sha_mismatch(candidate={sha_mismatch_detail['candidate_id']}, "
                    f"expected={sha_mismatch_detail['declared_structure_sha256'][:12]}, "
                    f"actual={sha_mismatch_detail['actual_structure_sha256'][:12]})"
                )
            if chiral_verdict == "CONTRADICTED":
                reasons.append(f"chiral_volume_sign_inversion({chiral_inv}/{chirality_rep['evaluated_centers'] if chirality_rep else '?'})")
            if proxy_subs > 0 or chem_proxy_fail:
                reasons.append(f"chemical_identity_or_proxy_contradiction(proxy_subs={proxy_subs})")
            if rec_mutations > 0:
                reasons.append(
                    f"locked_receptor_mutated({rec_mutations}"
                    + (f"; missing={missing_locked_receptors}" if missing_locked_receptors else "")
                    + ")"
                )
            if boltz_preflight_failed:
                reasons.append(
                    f"boltz_parse_verification_failed({'; '.join(boltz_problems[:4])})"
                )
            reason_str = "; ".join(reasons)
            gen_status = "INELIGIBLE_CONTRADICTED"
            bb_status = "INELIGIBLE_CONTRADICTED"
        elif plugin_overall in ("REJECTED", "CONTRADICTED"):
            reason_str = f"plugin_verdict={plugin_overall} ({'; '.join(verdicts.get('rejection_reasons') or ()) or 'rejected'})"
            gen_status = "INELIGIBLE_CONTRADICTED" if plugin_overall == "CONTRADICTED" else "INELIGIBLE_REJECTED"
            bb_status = gen_status
        elif any(item.get("verdict") == "FAIL" for item in target_closures.values()):
            reason_str = "declared_target_closure_failed"
            gen_status = bb_status = "INELIGIBLE_REJECTED"
        elif closure_failed:
            c_reasons = []
            if not (closure_rep or {}).get("bond_length_in_range"):
                c_reasons.append(f"closure_bond_out_of_range({(closure_rep or {}).get('bond_length_angstrom')})")
            if (closure_rep or {}).get("struct_conn_ok") is False:
                c_reasons.append("missing_required_struct_conn")
            if (closure_rep or {}).get("residual_oxt_present"):
                c_reasons.append("residual_oxt_present")
            reason_str = "; ".join(c_reasons) or "closure_geometry_failed"
            gen_status = "INELIGIBLE_REJECTED"
            bb_status = "INELIGIBLE_REJECTED"
        elif bb_clash_failed:
            reason_str = f"intra_ring_backbone_clashes({clash_rep.get('intra_ring_backbone_clash_count')})"
            gen_status = "INELIGIBLE_REJECTED"
            bb_status = "INELIGIBLE_REJECTED"
        elif ambiguous_target or (len(cohort_names) > 1 and cohort_name is None and not target_only):
            reason_str = "ambiguous_target_spec" if ambiguous_target else "ambiguous_coordinate_cohort"
            missing_dims.append("target_spec_attribution" if ambiguous_target else "cohort_attribution")
            gen_status = bb_status = "INELIGIBLE_UNASSESSED"
        elif sha_hits and matched_cand is None:
            reason_str = "ambiguous_coordinate_member"
            missing_dims.append("structure_member_attribution")
            gen_status = bb_status = "INELIGIBLE_UNASSESSED"
        elif not schema_validation["valid"]:
            reason_str = f"schema_validation_failed({'; '.join(schema_validation['errors'][:3])})"
            gen_status = "INELIGIBLE_UNASSESSED"
            bb_status = "INELIGIBLE_UNASSESSED"
        elif unresolved_targets or not evaluate_chains:
            reason_str = "declared_target_chain_unresolved" if unresolved_targets else "required_ligand_chain_unresolved"
            gen_status = "INELIGIBLE_UNASSESSED"
            bb_status = "INELIGIBLE_UNASSESSED"
        elif closure_unassessed or target_closure_unassessed:
            reason_str = ("declared_target_closure_unassessed" if target_closure_unassessed
                          else f"closure_unassessed({(closure_rep or {}).get('reason') or closure_chem})")
            gen_status = "INELIGIBLE_UNASSESSED"
            bb_status = "INELIGIBLE_UNASSESSED"
        elif plugin_overall in ("INSUFFICIENT_EVIDENCE", "UNASSESSED"):
            reason_str = f"plugin_verdict={plugin_overall} ({'; '.join(verdicts.get('insufficient_evidence_reasons') or ()) or 'insufficient_evidence'})"
            gen_status = "INELIGIBLE_UNASSESSED"
            bb_status = "INELIGIBLE_UNASSESSED"
        elif valid_sc_frac is not None and valid_sc_frac == 0.0 and (valid_bb_frac or 0.0) >= 0.99:
            # Legitimate backbone-only intermediate (conserved intact backbone, only sidechains unplaced):
            # eligible ONLY for backbone_downstream, blocked for general all-atom downstream!
            reason_str = (
                f"unplaced_sidechains(origin={origin_sc}); valid_backbone_fraction={valid_bb_frac}; "
                "all_atom_clash=UNASSESSED; eligible for backbone_downstream only"
            )
            gen_status = "BACKBONE_ONLY_ELIGIBLE"
            bb_status = "BACKBONE_ONLY_ELIGIBLE"
        elif lig_summary is not None and not lig_operational_sc_ok:
            reason_str = (
                f"incomplete_sidechain_atoms(valid_sidechain_atom_fraction={valid_sc_frac}); "
                "all_atom_clash=UNASSESSED"
            )
            gen_status = "INELIGIBLE_UNASSESSED"
            bb_status = "BACKBONE_ONLY_ELIGIBLE" if (valid_bb_frac or 0.0) >= 0.99 else "INELIGIBLE_UNASSESSED"
        else:
            reason_str = "verified_eligible"
            gen_status = "ELIGIBLE"
            bb_status = "ELIGIBLE"

        for purpose, status in (
            (consumption_gate.PURPOSE_GENERAL, gen_status),
            (consumption_gate.PURPOSE_BACKBONE, bb_status),
        ):
            eligibility_rows.append({
                "member_id": str(member_id),
                "structure_sha256": sha,
                "criteria_sha256": criteria_sha_bound,
                "output_name": out_name,
                "downstream_purpose": purpose,
                "eligibility_status": status,
                "reason": reason_str,
                "missing_dimensions": list(missing_dims),
                "verified_dimensions": list(verified_dims),
                "conformer_digest": measured["conformer_digest"],
            })

    # Strict single-candidate isolation for unmatched cohort members in a structural cohort:
    # If candidate B in a structural batch declared an unmatched structure SHA or lacks coordinates
    # altogether, block ONLY B with an explicit per-member reason (never tainting healthy sibling A,
    # and never substituting outer candidate-cohort.json SHA to let a coordinate-less member pass).
    if struct_outputs and cand_list:
        for cand in cand_list:
            cidx = int(cand["_index"])
            if cidx in matched_cand_indices or cidx in sha_mismatched_cand_indices:
                continue
            mid = str(cand.get("member_id") or cand.get("candidate_id") or f"cand-{cidx:03d}")
            primary_decl = cand.get("_primary_declared_sha")
            c_lin = cand.get("evaluation_lineage") if isinstance(cand.get("evaluation_lineage"), Mapping) else {}
            c_crit = str(
                c_lin.get("evaluation_criteria_sha256")
                or cand.get("criteria_sha256")
                or layer1.get("evaluation_criteria_sha256")
                or ""
            ).strip()
            if cidx in ambiguous_indices:
                status = "INELIGIBLE_UNASSESSED"
                s_sha_val = str(primary_decl or "")
                reason_val = "ambiguous_coordinate_member"
                missing_d = ["structure_member_attribution"]
            elif primary_decl:
                status = "INELIGIBLE_CONTRADICTED"
                s_sha_val = str(primary_decl)
                reason_val = (
                    f"declared_structure_sha_missing_or_mismatch(candidate={mid}, "
                    f"expected={str(primary_decl)[:12]})"
                )
                missing_d = ["structure_sha_match"]
            else:
                status = "INELIGIBLE_UNASSESSED"
                s_sha_val = ""
                reason_val = f"missing_structure_coordinates(candidate={mid})"
                missing_d = ["structure_coordinates"]
            for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                eligibility_rows.append({
                    "member_id": mid,
                    "structure_sha256": s_sha_val,
                    "criteria_sha256": c_crit,
                    "output_name": cohort_name,
                    "downstream_purpose": purpose,
                    "eligibility_status": status,
                    "reason": reason_val,
                    "missing_dimensions": list(missing_d),
                    "verified_dimensions": [],
                })

    # Also check MPNN / sequence-design cohorts that have no structure outputs for receptor mutations
    # (including legacy MPNN@1 slash-delimited `seqA/seqB` format, even when schema_valid == False!).
    if not struct_outputs and isinstance(cohort_doc, Mapping):
        cohort_file_sha = staged_files[cohort_name][1] if cohort_name in staged_files else None
        model_id_meta = (
            (cohort_doc.get("produced_by") or {}).get("model_identity")
            if isinstance(cohort_doc.get("produced_by"), Mapping)
            else {}
        )
        designed_chains_str = str((model_id_meta or {}).get("designed_chains") or "")
        declared_chain_order = [c.strip() for c in designed_chains_str.split(",") if c.strip()]
        ts_entity_order = [
            str(e.get("chain") or "").strip()
            for e in (target_spec_doc.get("entities") or ())
            if isinstance(e, Mapping) and str(e.get("chain") or "").strip()
        ] if isinstance(target_spec_doc, Mapping) else []

        parent_struct_cache: dict[str, sm.ParsedStructure | None] = {}
        if ref_struct_sha and ref_struct_parsed is not None:
            parent_struct_cache[ref_struct_sha.lower()] = ref_struct_parsed

        def _parent_structure_for_sha(sha_hint: str | None) -> sm.ParsedStructure | None:
            key = str(sha_hint or "").strip().lower()
            if not key:
                return ref_struct_parsed
            if key in parent_struct_cache:
                return parent_struct_cache[key]
            found = None
            if assets is not None and conn is not None:
                try:
                    prow = conn.execute(
                        """SELECT artifact_ref, sha256, rel_path FROM artifacts
                           WHERE run_id=? AND sha256=? AND published=1
                             AND (rel_path LIKE '%.cif' OR rel_path LIKE '%.pdb'
                                  OR kind IN ('mmcif_structure', 'pdb_structure', 'predicted_structure', 'designed_structure'))
                           ORDER BY rowid ASC LIMIT 1""",
                        (run_id, key),
                    ).fetchone()
                    if prow:
                        pbytes = assets.read_bytes(prow[0], expected_sha256=prow[1])
                        found = sm.parse_structure_text(
                            pbytes.decode("utf-8", errors="replace"),
                            source_path=str(prow[2]),
                        )
                except Exception:
                    found = None
            parent_struct_cache[key] = found
            return found

        for idx, cand in enumerate(cand_list):
            member_id = str(cand.get("member_id") or cand.get("candidate_id") or f"cand-{idx:03d}")
            # A sequence design has no structure of its own, so every row below is keyed by the backbone it
            # was designed on. This says which design the row is about; the backbone cannot. The rows above
            # record nothing here, and leaving a row without an entity is always the safe direction: a row
            # with none is read together with every record of its key and the merge keeps the worst, so it
            # can only block more. Writing one there would cost: a struct output is keyed by the member's
            # own coordinates, where an entity can only part a member from itself.
            parent_sha_hint = (
                (cand.get("structure") or {}).get("parent_structure_sha256")
                or (cand.get("evaluation_lineage") or {}).get("input_structure_sha256")
                or (cand.get("structure") or {}).get("sha256")
                or ref_struct_sha
            )
            parent_struct = _parent_structure_for_sha(parent_sha_hint)
            seq_poly_type: str | None = None
            seq_cyclic: bool | None = None
            if parent_struct is not None and parent_struct.chains:
                cand_cm = (cand.get("chain_mapping") if isinstance(cand.get("chain_mapping"), Mapping) else None) or chain_mapping
                req_binder = cand.get("binder_chain")
                if not req_binder and isinstance(cand.get("designed_chains"), list) and len(cand["designed_chains"]) == 1:
                    req_binder = cand["designed_chains"][0]
                _, parent_lig_id, _ = sm.resolve_chain_roles(
                    parent_struct,
                    receptor_chains=target_intent["target_chains"],
                    binder_chains=target_intent["binder_chains"],
                    chain_mapping=cand_cm,
                    requested_binder=str(req_binder).strip() if req_binder else None,
                )
                parent_lig = parent_struct.chain(parent_lig_id) if parent_lig_id else None
                if parent_lig is not None and parent_lig.is_nucleic_acid:
                    seq_poly_type = parent_lig.polymer_type
                    seq_cyclic = _resolve_nucleic_topology_evidence(
                        parent_struct,
                        parent_lig,
                        target_spec_doc=target_spec_doc,
                        criteria_doc=criteria_doc,
                    )
            seq_member_entity = member_entity_digest(cand, polymer_type=seq_poly_type, cyclic=seq_cyclic)
            verdicts = cand.get("verdicts") if isinstance(cand.get("verdicts"), Mapping) else {}
            plugin_overall = str(verdicts.get("overall_verdict") or "").upper()
            # 1) Explicit chain sequence map (`chain_sequences` / `sequences_by_chain`)
            seq_map: dict[str, str] = {}
            raw_seq_map = cand.get("chain_sequences") or cand.get("sequences_by_chain")
            if isinstance(raw_seq_map, Mapping):
                for k, v in raw_seq_map.items():
                    if isinstance(v, str) and v.strip():
                        seq_map[str(k).strip()] = v.strip().upper()

            # 2) Legacy MPNN@1 slash-delimited sequence (`seqA/seqB`) parsing
            raw_seq = str(cand.get("sequence") or "").strip().upper()
            if "/" in raw_seq and target_intent["locked_receptors"]:
                parts = [p.strip() for p in raw_seq.split("/") if p.strip()]
                # Match by declared chain order if lengths match; otherwise match by exact chain order or length
                mapped_from_slash: dict[str, str] = {}
                for chain_order in (declared_chain_order, sorted(declared_chain_order), ts_entity_order, sorted(target_intent["locked_receptors"])):
                    if chain_order and len(chain_order) == len(parts):
                        for ch_name, seg in zip(chain_order, parts):
                            mapped_from_slash.setdefault(ch_name, seg)
                        break
                if not mapped_from_slash:
                    # Fallback: align any slash segment whose length matches a locked receptor chain
                    used_parts: set[int] = set()
                    for rec_ch_id, ref_seq in sorted(target_intent["locked_receptors"].items()):
                        for pi, seg in enumerate(parts):
                            if pi not in used_parts and len(seg) == len(ref_seq):
                                mapped_from_slash[rec_ch_id] = seg
                                used_parts.add(pi)
                                break
                    # If still unmatched and locked receptor is chain A (first chain), check parts[0]
                    if not mapped_from_slash and parts:
                        first_rec = sorted(target_intent["locked_receptors"])[0]
                        mapped_from_slash[first_rec] = parts[0]
                for k, v in mapped_from_slash.items():
                    seq_map.setdefault(k, v)

            mut_count = 0
            mutated_chains: list[str] = []
            if target_intent["locked_receptors"] and seq_map:
                for rec_ch_id, ref_seq in target_intent["locked_receptors"].items():
                    obs_seq = seq_map.get(rec_ch_id)
                    if isinstance(obs_seq, str) and obs_seq:
                        diffs = sum(1 for a, b in zip(ref_seq, obs_seq) if a != b) + abs(len(ref_seq) - len(obs_seq))
                        if diffs > 0:
                            mut_count += diffs
                            mutated_chains.append(f"{rec_ch_id}:{diffs}/{len(ref_seq)}")

            s_sha = (
                (cand.get("structure") or {}).get("sha256")
                or (cand.get("evaluation_lineage") or {}).get("input_structure_sha256")
                or cohort_file_sha
                or hashlib.sha256(f"{job_id}:{member_id}".encode()).hexdigest()
            )
            seq_cand_lin = cand.get("evaluation_lineage") if isinstance(cand.get("evaluation_lineage"), Mapping) else {}
            seq_crit_sha = str(
                seq_cand_lin.get("evaluation_criteria_sha256")
                or cand.get("criteria_sha256")
                or layer1.get("evaluation_criteria_sha256")
                or ""
            ).strip()
            if mut_count > 0:
                total_receptor_mutations += mut_count
                for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                    eligibility_rows.append({
                        "member_id": member_id,
                        "structure_sha256": s_sha,
                        "criteria_sha256": seq_crit_sha,
                        "output_name": cohort_name,
                        "downstream_purpose": purpose,
                        "eligibility_status": "INELIGIBLE_CONTRADICTED",
                        "reason": f"locked_receptor_mutated({mut_count}; {', '.join(mutated_chains)})",
                        "member_entity_sha256": seq_member_entity,
                    })
            elif plugin_overall in ("REJECTED", "CONTRADICTED", "INSUFFICIENT_EVIDENCE", "UNASSESSED"):
                status = (
                    "INELIGIBLE_CONTRADICTED" if plugin_overall == "CONTRADICTED"
                    else ("INELIGIBLE_REJECTED" if plugin_overall == "REJECTED" else "INELIGIBLE_UNASSESSED")
                )
                for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                    eligibility_rows.append({
                        "member_id": member_id,
                        "structure_sha256": s_sha,
                        "criteria_sha256": seq_crit_sha,
                        "output_name": cohort_name,
                        "downstream_purpose": purpose,
                        "eligibility_status": status,
                        "reason": f"plugin_verdict={plugin_overall}",
                        "member_entity_sha256": seq_member_entity,
                    })
            elif not schema_validation["valid"]:
                for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                    eligibility_rows.append({
                        "member_id": member_id,
                        "structure_sha256": s_sha,
                        "criteria_sha256": seq_crit_sha,
                        "output_name": cohort_name,
                        "downstream_purpose": purpose,
                        "eligibility_status": "INELIGIBLE_UNASSESSED",
                        "reason": f"schema_validation_failed({'; '.join(schema_validation['errors'][:3])})",
                        "member_entity_sha256": seq_member_entity,
                    })
            else:
                for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                    eligibility_rows.append({
                        "member_id": member_id,
                        "structure_sha256": s_sha,
                        "criteria_sha256": seq_crit_sha,
                        "output_name": cohort_name,
                        "downstream_purpose": purpose,
                        "eligibility_status": "ELIGIBLE",
                        "reason": "verified_sequence_cohort_eligible",
                        "member_entity_sha256": seq_member_entity,
                    })

    # Handle native empty cohort (`candidates == []`) explicitly so downstream converges to SKIPPED_UPSTREAM_EMPTY!
    if not struct_outputs and isinstance(cohort_doc, Mapping) and len(cand_list) == 0:
        cohort_file_sha = (
            staged_files[cohort_name][1]
            if cohort_name in staged_files
            else hashlib.sha256(f"{job_id}:native_empty".encode()).hexdigest()
        )
        criteria_sha_bound = str(layer1.get("evaluation_criteria_sha256") or "")
        for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
            eligibility_rows.append({
                "member_id": "__NATIVE_EMPTY_COHORT__",
                "structure_sha256": cohort_file_sha,
                "criteria_sha256": criteria_sha_bound,
                "output_name": cohort_name,
                "downstream_purpose": purpose,
                "eligibility_status": consumption_gate.NATIVE_EMPTY_STATUS,
                "reason": "native_empty_cohort_zero_candidates",
                "missing_dimensions": [],
                "verified_dimensions": [],
            })

    closure_gaps = {}
    if cohort_name in staged_files:
        closure_gaps = _unassessed_closure_readings(target_spec_doc, cohort_doc, ref_coordinates, ref_struct_sha)

    # Overall scientific verdict for the receipt
    gen_statuses = [
        r["eligibility_status"]
        for r in eligibility_rows
        if r["downstream_purpose"] == consumption_gate.PURPOSE_GENERAL
    ]
    if total_receptor_mutations > 0 or "INELIGIBLE_CONTRADICTED" in gen_statuses:
        if any(s == "ELIGIBLE" for s in gen_statuses):
            # Mixed cohort: healthy siblings exist alongside contradicted members
            overall_verdict = "VERIFIED"
        else:
            overall_verdict = "CONTRADICTED"
    elif gen_statuses and all(s == consumption_gate.NATIVE_EMPTY_STATUS for s in gen_statuses):
        overall_verdict = "NATIVE_EMPTY_COHORT"
    elif gen_statuses and all(s == "INELIGIBLE_REJECTED" for s in gen_statuses):
        overall_verdict = "REJECTED"
    elif gen_statuses and all(s == "BACKBONE_ONLY_ELIGIBLE" for s in gen_statuses):
        overall_verdict = "BACKBONE_ONLY_VERIFIED"
    elif gen_statuses and any(s == "ELIGIBLE" for s in gen_statuses):
        overall_verdict = "VERIFIED"
    elif gen_statuses and all(s == "INELIGIBLE_UNASSESSED" for s in gen_statuses):
        overall_verdict = "UNASSESSED"
    else:
        overall_verdict = "VERIFIED" if schema_validation["valid"] else "UNASSESSED"

    from .macrocycle_assessment import observations
    closure_observations = observations(layer1, struct_reports, criteria_doc, cand_list, subjects=subjects)
    _previous_scope_corrections(conn, assets, run_id, job_id, struct_reports, eligibility_rows)
    # Producer metadata alone is not an independent check. Only this verifier
    # knows which of its checks ran; the Job host never inspects their names.
    applicable = bool(struct_reports or schema_checks or eligibility_rows or
                      any(value for key, value in layer2.items() if key != "produced_by_summary"))
    return {
        **({} if applicable else {"applicable": False, "reason": "no applicable checks for these outputs"}),
        "schema": RECEIPT_SCHEMA,
        "frozen_closure_version": CLOSURE_OBSERVATION,
        "frozen_closure_observations": [r for r in closure_observations if r.get("measured_coordinate", True)],
        "frozen_closure_missing": [r for r in closure_observations if not r.get("measured_coordinate", True)],
        "job_id": job_id,
        "run_id": run_id,
        "capability": capability,
        "operator_version": sm.OPERATOR_VERSION,
        "scope_verifier_version": "gx.scoped_structure/1",
        "published_outputs": [
            {"output_name": name, "sha256": sha}
            for name, (_, sha) in sorted(staged_files.items())
        ],
        "layer1_frozen_intent": layer1,
        "layer2_model_actual_read": layer2,
        "layer3_coordinate_recomputation": {
            "structure_count": len(struct_reports),
            "total_chiral_inversions": total_chiral_inversions,
            "total_receptor_mutations": total_receptor_mutations,
            "total_origin_unplaced_sidechain_atoms": total_origin_unplaced_sc,
            "total_cross_interface_severe_clashes": (cross_clash_range[0] if cross_clash_range[0] == cross_clash_range[1] else None),
            "total_cross_interface_severe_clash_range": cross_clash_range,
            "structures": struct_reports,
        },
        **({"unassessed_measurements": {staged_files[cohort_name][1]: closure_gaps}} if closure_gaps else {}),
        "schema_validation": schema_validation,
        "consumption_eligibility": eligibility_rows,
        "overall_scientific_verdict": overall_verdict,
    }


def evaluated_coordinate_row(receipt, sha, output_name=None):
    """Resolve the sealed coordinate measurement on this job's actual output."""
    rows = [row for row in (receipt.get("layer3_coordinate_recomputation") or {}).get("structures", ())
            if row.get("sha256") == sha and (output_name is None or row.get("output_name") == output_name)]
    return rows[0] if len(rows) == 1 else {}


def evaluated_selection(row):
    """The model and chain instances a coordinate measurement row evaluated, as coordinate_facts selects them."""
    interface = row.get("clashes_and_hotspots") or {}
    chains = {row.get("receptor_chain"), row.get("ligand_chain"), *row.get("evaluated_target_chains", {}),
              *row.get("coordinate_chains", ()), *interface.get("receptor_chains", ())}
    model = (row.get("model_selection") or {}).get("model")
    return {"model_id": str(model) if model is not None else None, "chains": tuple(sorted(ch for ch in chains if ch))}
