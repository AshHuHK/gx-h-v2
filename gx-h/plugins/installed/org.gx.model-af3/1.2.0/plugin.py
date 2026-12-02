"""AlphaFold 3 Wave 2 plugin: orthogonal cyclic macrocycle co-folding (@1) and
normalized MSA/template search (@2).

1. ``af3-macrocycle-cofold-eval@1``:
   - ``structure`` (required): macrocycle monomer or target+macrocycle complex
   - ``target_spec`` (required, governed): gx.target_spec/1 or gx.target_spec/2
   - ``evaluation_criteria`` (optional, governed): gx.evaluation_criteria/2
   - ``target_msa_data`` (optional): data.json produced by af3-msa-template-search@1 or @2

2. ``af3-msa-template-search@2``:
   - ``input`` (required): AF3 request JSON, parseable TargetSpec JSON, mmCIF/PDB structure,
     or FASTA/plain protein sequence
   - ``target_spec`` (optional): parseable TargetSpec JSON supplying target_chain_id
"""
import json
import math
from pathlib import Path
import re

METHOD = "af3-macrocycle-cofold-eval@2"
SEARCH_V3 = "af3-msa-template-search@3"

ROLES = ("structure", "target_spec", "evaluation_criteria", "target_msa_data")
REQUIRED_GOVERNED_ROLES = ("target_spec", "evaluation_criteria")
MODES = ("auto", "monomer", "complex")
CYCLIC_OPTS = ("inherit", "true", "false")
ALLOWED_PARAMS = frozenset({
    "mode",
    "cyclic",
    "binder_chain",
    "seed",
    "diffusion_samples",
    "recycles",
    "buckets",
    "hotspot_contact_cutoff",
    "forbidden_clearance_angstrom",
})
SEARCH_V3_PARAMS = frozenset({"max_template_date", "threads", "templates", "chain_id"})

_AA3_TO_1 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "MSE": "M", "SEC": "C", "PYL": "K", "HYP": "P", "SEP": "S",
    "TPO": "T", "PTR": "Y", "CSO": "C", "CSD": "C", "CME": "C",
    "MLY": "K", "KCX": "K", "PCA": "E",
}
_VALID_AA = frozenset("ACDEFGHIKLMNPQRSTVWY")


def _norm_opt(name, val):
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, str) and val.strip().lower() in CYCLIC_OPTS:
        return val.strip().lower()
    raise ValueError(f"{name} must be one of {list(CYCLIC_OPTS)}")


def _parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")

    if given.get("mode") not in MODES:
        raise ValueError(f"mode must be one of {list(MODES)}")
    given["cyclic"] = _norm_opt("cyclic", given.get("cyclic", "inherit"))

    binder_chain = given.get("binder_chain", "")
    if not isinstance(binder_chain, str) or binder_chain.startswith("-"):
        raise ValueError("binder_chain must be a string not starting with '-'")
    given["binder_chain"] = binder_chain

    for name, lo, hi in (("seed", 0, 1000000), ("diffusion_samples", 1, 5), ("recycles", 1, 10)):
        val = given.get(name)
        if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
            raise ValueError(f"{name} must be an integer from {lo} to {hi}")

    buckets = str(given.get("buckets", "256,512,768,1024")).strip()
    if not buckets or not all(p.strip().isdigit() for p in buckets.split(",")):
        raise ValueError("buckets must be a comma-separated list of positive integers")
    given["buckets"] = buckets

    cutoff = given.get("hotspot_contact_cutoff", 4.0)
    if isinstance(cutoff, bool) or not isinstance(cutoff, (int, float)) or not math.isfinite(float(cutoff)) or not (0.5 <= float(cutoff) <= 100.0):
        raise ValueError("hotspot_contact_cutoff must be a finite number in [0.5, 100]")

    forb = given.get("forbidden_clearance_angstrom", -1.0)
    if isinstance(forb, bool) or not isinstance(forb, (int, float)) or not math.isfinite(float(forb)):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or in (0, 100]")
    if float(forb) != -1.0 and not (0.0 < float(forb) <= 100.0):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or in (0, 100]")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3, 4):
        raise ValueError("Supply [structure, target_spec], [..., evaluation_criteria], or [..., evaluation_criteria, target_msa_data]")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) == 2:
        return {"structure": refs[0], "target_spec": refs[1], "evaluation_criteria": refs[1], "target_msa_data": refs[1]}, clean
    if len(refs) == 3:
        return {"structure": refs[0], "target_spec": refs[1], "evaluation_criteria": refs[2], "target_msa_data": refs[1]}, clean
    if len(refs) == 4:
        return {"structure": refs[0], "target_spec": refs[1], "evaluation_criteria": refs[2], "target_msa_data": refs[3]}, clean
    raise ValueError("Supply 2, 3, or 4 inputs")


def project(content):
    if not isinstance(content, dict) or not str(content.get("schema", "")).startswith("gx.candidate_cohort/"):
        return content
    candidates = content.get("candidates", [])
    cand = candidates[0] if candidates else {}
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "msa_reuse": content.get("msa_reuse"),
        "highfold4_connectivity": content.get("highfold4_connectivity"),
        "denominators": content.get("denominators"),
        "evaluation_id": cand.get("evaluation_id"),
        "canonical_entity_key": cand.get("canonical_entity_key"),
        "closure": cand.get("closure"),
        "topology_evidence": cand.get("topology_evidence"),
        "verdicts": cand.get("verdicts"),
        "raw_measurements": cand.get("raw_measurements"),
        "scores": cand.get("scores", []),
        "output_terms": content.get("output_terms"),
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


# --- af3-msa-template-search@2 (normalized MSA/template search) ---

def _search_v2_parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - SEARCH_V3_PARAMS)
    if unknown:
        raise ValueError(f"{SEARCH_V3} takes no parameter(s) {unknown}")
    date = given.get("max_template_date")
    if not isinstance(date, str) or len(date) != 10 or date[4] != "-" or date[7] != "-":
        raise ValueError("max_template_date must be YYYY-MM-DD")
    threads = given.get("threads")
    if not isinstance(threads, int) or isinstance(threads, bool) or threads < 1:
        raise ValueError("threads must be a positive integer")
    templates = given.get("templates")
    if isinstance(templates, bool) or not isinstance(templates, str) or templates.strip().lower() not in ("true", "false"):
        raise ValueError("templates must be the string 'true' or 'false'")
    chain_id = given.get("chain_id", "")
    if not isinstance(chain_id, str) or chain_id.startswith("-"):
        raise ValueError("chain_id must be a string not starting with '-'")
    given["chain_id"] = chain_id.strip()
    return given


def _quick_structure_chains(text, is_cif):
    chains = {}
    order = {}
    if is_cif:
        lines = text.splitlines()
        i, n = 0, len(lines)
        while i < n:
            if lines[i].strip() != "loop_":
                i += 1
                continue
            i += 1
            cols = []
            while i < n and lines[i].strip().startswith("_"):
                cols.append(lines[i].strip().split()[0])
                i += 1
            if not any(c.startswith("_atom_site.") for c in cols):
                continue
            ig = cols.index("_atom_site.group_PDB") if "_atom_site.group_PDB" in cols else -1
            ic = cols.index("_atom_site.label_comp_id") if "_atom_site.label_comp_id" in cols else (
                cols.index("_atom_site.auth_comp_id") if "_atom_site.auth_comp_id" in cols else -1
            )
            ia = cols.index("_atom_site.auth_asym_id") if "_atom_site.auth_asym_id" in cols else (
                cols.index("_atom_site.label_asym_id") if "_atom_site.label_asym_id" in cols else -1
            )
            isq = cols.index("_atom_site.auth_seq_id") if "_atom_site.auth_seq_id" in cols else (
                cols.index("_atom_site.label_seq_id") if "_atom_site.label_seq_id" in cols else -1
            )
            while i < n:
                s = lines[i].strip()
                if not s or s.startswith("#"):
                    i += 1
                    continue
                if s.startswith("loop_") or s.startswith("_") or s.startswith("data_") or s.startswith("save_"):
                    break
                toks = s.split()
                i += 1
                if len(toks) < len(cols):
                    continue
                if ig >= 0 and toks[ig] not in ("ATOM", "HETATM"):
                    continue
                comp = toks[ic].upper() if ic >= 0 else ""
                aa = _AA3_TO_1.get(comp)
                if not aa or (ig >= 0 and toks[ig] == "HETATM" and comp not in ("MSE", "SEC", "PYL")):
                    continue
                cid = toks[ia] if ia >= 0 else "A"
                rkey = toks[isq] if isq >= 0 else ""
                chains.setdefault(cid, {})
                order.setdefault(cid, [])
                if rkey not in chains[cid]:
                    chains[cid][rkey] = aa
                    order[cid].append(rkey)
    else:
        for line in text.splitlines():
            if line.startswith("ENDMDL"):
                break
            rec = line[:6].strip()
            if rec not in ("ATOM", "HETATM") or len(line) < 27:
                continue
            comp = line[17:20].strip().upper()
            aa = _AA3_TO_1.get(comp)
            if not aa or (rec == "HETATM" and comp not in ("MSE", "SEC", "PYL")):
                continue
            cid = line[21:22].strip() or "A"
            rkey = (line[22:26].strip(), line[26:27].strip())
            chains.setdefault(cid, {})
            order.setdefault(cid, [])
            if rkey not in chains[cid]:
                chains[cid][rkey] = aa
                order[cid].append(rkey)
    return {c: "".join(chains[c][k] for k in order[c]) for c in order if len(order[c]) >= 5}


def _validate_concrete_search_v2_input(ctx, inputs, params):
    meta = ctx.describe(inputs[0])
    raw = ctx.read_bytes(inputs[0], expected_sha256=meta["sha256"])
    text = raw.decode("utf-8", errors="replace")
    suffix = Path(meta.get("rel_path") or "").suffix.lower()
    chain_sel = params.get("chain_id", "")
    if not chain_sel and len(inputs) == 2:
        ts_meta = ctx.describe(inputs[1])
        try:
            ts_doc = json.loads(ctx.read_bytes(inputs[1], expected_sha256=ts_meta["sha256"]).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"Optional target_spec input is not valid JSON: {exc}") from exc
        if isinstance(ts_doc, dict):
            chain_sel = str(
                ts_doc.get("target_chain_id")
                or ts_doc.get("receptor_chain_id")
                or (ts_doc.get("target") or {}).get("chain_id")
                or ""
            ).strip()

    stripped = text.lstrip()
    if suffix == ".json" or stripped.startswith("{"):
        try:
            doc = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"JSON input could not be parsed: {exc}") from exc
        if isinstance(doc, dict) and isinstance(doc.get("sequences"), list) and doc["sequences"]:
            return
        if isinstance(doc, dict) and (
            str(doc.get("schema") or "").startswith("gx.target_spec/")
            or any(k in doc for k in ("target_sequence", "receptor_sequence", "target_chain_id", "receptor_chain_id"))
        ):
            seq = (
                doc.get("target_sequence")
                or doc.get("receptor_sequence")
                or doc.get("sequence")
                or (doc.get("target") or {}).get("sequence")
                or ""
            )
            if seq:
                return
        raise ValueError("JSON input must be an AF3 request JSON ('sequences') or a parseable TargetSpec JSON with sequence")

    if suffix in (".cif", ".mmcif") or "_atom_site." in text:
        chains = _quick_structure_chains(text, is_cif=True)
    elif suffix == ".pdb" or re.search(r"^ATOM\s+\d+", text, re.MULTILINE):
        chains = _quick_structure_chains(text, is_cif=False)
    else:
        chains = None

    if chains is not None:
        if not chains:
            raise ValueError("No polymer protein chains found in supplied structure")
        if chain_sel:
            if chain_sel not in chains:
                raise ValueError(f"Requested chain_id {chain_sel!r} not in structure chains {sorted(chains)}")
            return
        if len(chains) > 1 and len(set(chains.values())) > 1:
            raise ValueError(
                f"Ambiguous multi-chain structure with distinct chains {sorted(chains)}; "
                "specify parameters.chain_id or supply a bound TargetSpec as the second input"
            )
        return

    # FASTA / UniProt flatfile / plain sequence
    if re.search(r"^SQ\s+SEQUENCE\b", text, re.MULTILINE) or stripped.startswith(">"):
        return
    compact = "".join(stripped.split()).upper()
    if len(compact) >= 5 and all(ch in _VALID_AA for ch in compact):
        return
    raise ValueError(
        "Supply an AF3 request JSON, parseable TargetSpec JSON, mmCIF/PDB structure, or FASTA/protein sequence"
    )


def validate_search_v2(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (1, 2):
        raise ValueError("Supply [input] or [input, target_spec] (AF3 request JSON, TargetSpec, mmCIF/PDB, or FASTA/sequence)")
    clean = _search_v2_parameters(parameters)
    if all(ref not in producers for ref in inputs):
        _validate_concrete_search_v2_input(ctx, inputs, clean)


def bind_search_v2(ctx, capability, refs, parameters):
    clean = _search_v2_parameters(parameters)
    if len(refs) == 1:
        return {"input": refs[0], "target_spec": refs[0]}, clean
    if len(refs) == 2:
        return {"input": refs[0], "target_spec": refs[1]}, clean
    raise ValueError("Supply 1 or 2 inputs")


def project_search_v2(content):
    if not isinstance(content, dict) or content.get("schema") != "gx.af3_search/1":
        return content
    return {
        "schema": content["schema"],
        "name": content.get("name"),
        "settings": content.get("settings"),
        "input_normalization": content.get("input_normalization"),
        "denominators": content.get("denominators"),
        "device": content.get("device"),
        "elapsed_seconds": content.get("elapsed_seconds"),
        "chains": [
            {k: row.get(k) for k in ("id", "kind", "sequence_length", "unpaired_msa_depth", "template_count")}
            for row in content.get("chains", [])
        ],
        "read_full_record_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


FOLD = "af3-fold@2"
FOLD_PARAMETERS = ("seed", "diffusion_samples", "recycles", "buckets")


def _fold_parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - set(FOLD_PARAMETERS))
    if unknown:
        raise ValueError(f"{FOLD} takes no parameter(s) {unknown}")
    for name in ("seed", "diffusion_samples", "recycles"):
        value = given.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    buckets = given.get("buckets")
    if not isinstance(buckets, str) or not buckets.strip():
        raise ValueError("buckets must be a comma separated string of token bucket sizes")
    for piece in buckets.split(","):
        if not piece.strip().isdigit():
            raise ValueError(f"bucket {piece!r} is not a positive integer")
    return given


def validate_fold(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 1:
        raise ValueError("Supply exactly one AlphaFold 3 input JSON, normally the data.json an "
                         "af3-msa-template-search produced. This capability does not search: it "
                         "folds the features the request carries")
    _fold_parameters(parameters)


def bind_fold(ctx, capability, refs, parameters):
    _fold_parameters(parameters)
    if len(refs) != 1:
        raise ValueError("Supply exactly one AlphaFold 3 input JSON")
    return {"request": refs[0]}, dict(parameters)


def project_fold(content):
    if not isinstance(content, dict) or content.get("schema") != "gx.af3_fold/1":
        return content
    return {
        "schema": content["schema"],
        "name": content.get("name"),
        "settings": content.get("settings"),
        "msa": content.get("msa"),
        "denominators": content.get("denominators"),
        "model_confidences": content.get("model_confidences"),
        "output_terms": content.get("output_terms"),
        "read_full_record_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/af3-fold.json")
    ctx.capabilities.add_manifest("methods/af3-macrocycle-cofold-eval.json")
    ctx.capabilities.add_manifest("methods/af3-msa-template-search-v3.json")
    ctx.goal_methods.register(FOLD, validate=validate_fold, bind=bind_fold, project=project_fold)
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
    ctx.goal_methods.register(SEARCH_V3, validate=validate_search_v2, bind=bind_search_v2, project=project_search_v2)
