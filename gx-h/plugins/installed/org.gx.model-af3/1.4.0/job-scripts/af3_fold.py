"""Fold a prepared AlphaFold 3 request, using whatever MSA and templates it already carries.

This is the consuming half of the pair. ``af3_search.py`` runs upstream's data pipeline and
writes ``data.json``, upstream's own augmented input whose per-chain ``unpairedMsa`` is A3M
text and whose ``templates`` is a list. This runs inference over that file with
``--run_data_pipeline=false``, so the features used are exactly the ones that were searched
for and recorded, not a second search whose result nobody saw.

Why it is a separate capability from archived-fold-calibration: that one is a fixed
calibration. It verifies one registered specimen by digest, refuses anything else, and runs
with an empty MSA on purpose, which is what makes it a calibration. Teaching it to fold
arbitrary requests with arbitrary MSAs would destroy the only thing it is for.

What the record is for: the acceptance question is whether an MSA produced by the search is
actually consumed, so the record states the depth per chain as read FROM THE INPUT, next to
the same count read back from the file upstream wrote. ``msa: "empty"`` is what the archival
calibration reports; anything claiming to have consumed an MSA must not say that.

AlphaFold 3's output terms forbid using its predictions to train AF3-like structure
predictors, including by distillation, so TERMS_OF_USE.md is copied out beside every
prediction rather than being left in a directory nobody reads.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCHEMA = "gx.af3_fold/1"
RUNNER_SHA256 = "e429c22a1d1f36306c644238c5dd0058b4d9b4d847da158a0a3d583917baa26a"
WEIGHTS_SHA256 = "79c91d5401fb89ecbd1692c40eb2351db2772654c597f557d674cbc0fff05616"
WEIGHTS_NAME = "af3.bin.zst"


def digest(path: Path) -> str:
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def a3m_depth(text: str) -> int:
    return sum(1 for line in text.splitlines() if line.startswith(">")) if text else 0


def parse_a3m_query(text: str) -> tuple[str | None, str | None]:
    """Parse the first FASTA/A3M record and return (header, ungapped uppercase query sequence)."""
    header = None
    seq_parts: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">"):
            if header is not None:
                break
            header = line[1:].strip() or "query"
            continue
        if header is None:
            return None, None
        # In A3M format, lowercase letters are insertions and '-' are gaps.
        seq_parts.append("".join(ch for ch in line if ch.isupper()))
    query = "".join(seq_parts)
    if header is None or not query:
        return None, None
    return header, query


def validate_request_msas(document: dict) -> list[str]:
    """Fail closed if any protein chain's supplied unpairedMsa is malformed or mismatches its sequence."""
    issues = []
    for entry in document.get("sequences", []):
        kind = next(iter(entry))
        if kind != "protein":
            continue
        body = entry[kind]
        ids = body.get("id")
        chain_label = ",".join(ids) if isinstance(ids, list) else str(ids)
        seq = (body.get("sequence") or "").strip().upper()
        unpaired = body.get("unpairedMsa") or ""
        if not unpaired.strip():
            continue
        header, query = parse_a3m_query(unpaired)
        if header is None or query is None:
            issues.append(f"chain {chain_label}: malformed unpairedMsa (missing '>' header or query sequence)")
            continue
        if seq and query != seq:
            issues.append(
                f"chain {chain_label}: unpairedMsa query sequence mismatch "
                f"(a3m_len={len(query)} sha256={sha256_text(query)[:12]} != "
                f"seq_len={len(seq)} sha256={sha256_text(seq)[:12]})"
            )
    return issues


def chain_features(document: dict) -> list[dict]:
    """One row per chain.

    An AlphaFold 3 entry's `id` is a single chain id or a list of them, and upstream writes
    the list form: handed four identical protein chains as four entries, the data.json it
    echoes back collapses them into one entry with `"id": ["A","B","C","D"]`. Counting
    entries therefore counts something different on the way in and on the way out, and the
    difference is not an error -- it is upstream's canonical form for identical chains.
    Measured on 2026-11-30 (gxj_01m8nqtt6bf44kpmyc): a genuine 4-chain, 468-token prediction
    was reported FAILED by the echo check below because one side counted 4 and the other 1,
    while the structure itself carried 468 tokens over chains A-D with four chain_ptm values.
    A monomer is unaffected: one id yields one row, exactly as before.
    """
    rows = []
    for entry in document.get("sequences", []):
        kind = next(iter(entry))
        body = entry[kind]
        ids = body.get("id")
        seq = (body.get("sequence") or "").strip().upper()
        unpaired = body.get("unpairedMsa") or ""
        for chain_id in (ids if isinstance(ids, list) else [ids]):
            rows.append({
                "id": chain_id, "kind": kind,
                "sequence_length": len(seq),
                "sequence_sha256": sha256_text(seq) if seq else None,
                "unpaired_msa_depth": a3m_depth(unpaired),
                "unpaired_msa_sha256": sha256_text(unpaired) if unpaired else None,
                "paired_msa_depth": a3m_depth(body.get("pairedMsa") or ""),
                "template_count": len(body.get("templates") or []),
                "a3m_includes_query": bool(unpaired.strip()),
            })
    return rows


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--request", type=Path, required=True,
                   help="AF3 input JSON, normally data.json from af3_search")
    p.add_argument("--af3-source", type=Path, required=True)
    p.add_argument("--af3-python", type=Path, required=True)
    p.add_argument("--weights", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--diffusion-samples", type=int, required=True)
    p.add_argument("--recycles", type=int, required=True)
    p.add_argument("--buckets", required=True, help="comma separated token buckets")
    a = p.parse_args()

    runner = a.af3_source / "run_alphafold.py"
    for path, expect, what in ((runner, RUNNER_SHA256, "run_alphafold.py"),
                               (a.weights, WEIGHTS_SHA256, WEIGHTS_NAME)):
        if not path.is_file():
            p.error(f"{what} absent at {path}")
        got = digest(path)
        if got != expect:
            p.error(f"{what} is not the registered bytes ({got} != {expect})")
    if not a.af3_python.is_file():
        p.error(f"{a.af3_python} is absent")

    request = json.loads(a.request.read_text())
    name = request.get("name")
    if not isinstance(name, str) or not name:
        p.error("the request has no 'name'; upstream keys its output directory on that field")
    supplied = chain_features(request)
    if not supplied:
        p.error("the request declares no sequences")
    msa_issues = validate_request_msas(request)
    if msa_issues:
        p.error("invalid or mismatched MSA in request: " + "; ".join(msa_issues))

    a.out.mkdir(parents=True, exist_ok=True)
    started = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        # One checked parameter file under the name upstream expects, isolated from the other
        # versions on the shared weights mount, as the archival calibration does.
        params = work / "params"
        params.mkdir()
        (params / WEIGHTS_NAME).symlink_to(a.weights.resolve())
        result = work / "folds"
        cmd = [str(a.af3_python), "-I", "-B", str(runner),
               f"--json_path={a.request}", f"--model_dir={params}",
               f"--output_dir={result}",
               "--run_data_pipeline=false", "--run_inference=true",
               f"--num_diffusion_samples={a.diffusion_samples}",
               f"--num_recycles={a.recycles}", f"--buckets={a.buckets}"]
        env = dict(os.environ, XLA_PYTHON_CLIENT_PREALLOCATE="false", NUMPY_MADVISE_HUGEPAGE="0")
        log = a.out / "upstream-run.log"
        with log.open("w") as sink:
            run = subprocess.run(cmd, stdout=sink, stderr=subprocess.STDOUT, env=env, check=False)
        elapsed = round(time.time() - started, 1)

        produced = sorted(result.rglob("*_model.cif"))
        structures_dir = a.out / "structures"
        structures_dir.mkdir(exist_ok=True)
        confidences, terms, written, prediction_files = {}, None, [], []
        for cif in produced:
            rel_cif = f"structures/{cif.name}"
            target = structures_dir / cif.name
            shutil.copyfile(cif, target)
            written.append(rel_cif)
            prediction_files.append({"path": rel_cif, "sha256": digest(target), "bytes": target.stat().st_size})
            summary = cif.with_name(cif.name.replace("_model.cif", "_summary_confidences.json"))
            if summary.is_file():
                confidences[rel_cif] = json.loads(summary.read_text())
        for candidate in result.rglob("TERMS_OF_USE.md"):
            terms = "TERMS_OF_USE.md"
            shutil.copyfile(candidate, a.out / terms)
            break
        # Read the features back from whatever upstream wrote beside the prediction, so the
        # record is not only our own account of what we handed it.
        echoed = []
        for data_json in result.rglob(f"{name}_data.json"):
            echoed = chain_features(json.loads(data_json.read_text()))
            break

    depth = sum(row["unpaired_msa_depth"] for row in supplied)
    record = {
        "schema": SCHEMA,
        "name": name,
        "request_sha256": digest(a.request),
        "runner_sha256": RUNNER_SHA256,
        "weights": {"file": WEIGHTS_NAME, "sha256": WEIGHTS_SHA256},
        "settings": {"seed": a.seed, "diffusion_samples": a.diffusion_samples,
                     "recycles": a.recycles, "buckets": a.buckets,
                     "data_pipeline": "not run; features come from the request"},
        # The acceptance signal. "empty" is what a calibration with no MSA reports; a run that
        # claims to have consumed a searched MSA must not.
        "msa": "empty" if depth == 0 else f"supplied, {depth} sequences across all chains",
        "a3m_counting_semantics": {
            "includes_query": True,
            "deduplicated": "upstream_af3_data_pipeline",
            "truncated": "upstream_af3_defaults",
        },
        "chains_supplied": supplied,
        "chains_echoed_by_upstream": echoed,
        "predictions": written,
        "prediction_files": prediction_files,
        "model_confidences": confidences,
        "output_terms": terms,
        "elapsed_seconds": elapsed,
        "denominators": {"chains_requested": len(supplied),
                         "predictions_written": len(written),
                         "total_unpaired_msa_depth": depth,
                         "total_templates": sum(r["template_count"] for r in supplied)},
        "limitations": "An independent prediction, not experimental evidence. AlphaFold 3 output "
                       "terms forbid using predictions to train AF3-like structure predictors, "
                       "including by distillation; TERMS_OF_USE.md is copied out beside every "
                       "prediction. The features are whatever the request carried: this "
                       "capability does not search, so a request with an empty MSA yields a "
                       "single-sequence prediction and says so in the msa field.",
    }
    problems = []
    if run.returncode != 0:
        problems.append(f"upstream exited {run.returncode}")
    if not written:
        problems.append("no prediction was written")
    if terms is None:
        problems.append("upstream wrote no TERMS_OF_USE.md beside the prediction")
    if echoed and len(echoed) != len(supplied):
        problems.append(f"upstream echoed {len(echoed)} chains for {len(supplied)} supplied")
    record["problems"] = problems
    (a.out / "inference.json").write_text(json.dumps(record, indent=2) + "\n")

    if problems:
        print("af3_fold failed: " + "; ".join(problems), file=sys.stderr)
        print((a.out / "upstream-run.log").read_text(errors="replace")[-2000:], file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
