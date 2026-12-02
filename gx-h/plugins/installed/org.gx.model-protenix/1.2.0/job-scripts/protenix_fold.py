"""Independent structure prediction with a named Protenix checkpoint, offline.

Why this wrapper exists rather than calling the upstream CLI directly:

1. ``-n/--model_name`` defaults to ``protenix_base_default_v1.0.0``. Omitting it does not
   fail; it silently predicts with a different checkpoint. This script stages a run root
   whose ``checkpoint/`` holds exactly ONE file, the checkpoint whose bytes it just
   verified, named as the requested model. A mismatched name therefore finds no file and
   upstream reaches for the network, which a Job cannot do, so the run fails loudly
   instead of quietly answering with the wrong instrument.
2. Upstream resolves its six inference caches and its checkpoint directory from
   ``PROTENIX_ROOT_DIR`` and downloads whatever is missing. The staged root points
   ``common/`` at the declared cache mount, so a correct run never touches the network.
3. A failed individual input entry is swallowed: upstream logs it and still exits 0. This
   script compares the entries it asked for against the entries that actually produced a
   prediction and fails when they differ.
4. ``sample_<k>`` is a rank by ranking score, not generation order, so the record names it
   ``rank`` and never implies that sample 0 was produced first.

MSA is a parameter, not a policy. It defaults off because the station's MSA data is not
yet complete, and ``--use_msa false`` also suppresses RNA MSA upstream, so both switches
are passed explicitly and both are recorded as facts in the output.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SCHEMA = "gx.protenix_fold/1"

# Registered checkpoints. The digests are observations of the bytes on this host, confirmed
# correct by the operator; the upstream download URL answers 403 through this host's proxy,
# so they are not the upstream's own published claim. Recorded as such in the output.
REGISTERED = {
    "protenix-v2": {
        "sha256": "8f931f9774a396b67033d0e58628e1834f4a1448165e04254b40a780b0c0d599",
        "bytes": 1859785497,
        "params": "464.44 M",
        "training_cutoff": "2021-09-30",
    },
    "protenix_base_20250630_v1.0.0": {
        "sha256": "e850a6b16b3d254ba9a7f67cefd9b59e111fb2036ae036d2703d050aff6ab611",
        "bytes": 1475945945,
        "params": "368.48 M",
        "training_cutoff": "2025-06-30",
    },
}

# The six caches upstream would otherwise download. The last two are read on the template path.
CACHES = (
    "components.cif",
    "components.cif.rdkit_mol.pkl",
    "clusters-by-entity-40.txt",
    "obsolete_release_date.csv",
    "obsolete_to_successor.json",
    "release_date_cache.json",
)

SAMPLE_CIF = re.compile(r"^(?P<entry>.+)_sample_(?P<rank>\d+)\.cif$")


def digest(path: Path) -> str:
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_a3m_query(text: str) -> tuple[str | None, str | None]:
    """Parse the first FASTA/A3M record and return (header, ungapped uppercase query sequence)."""
    header = None
    seq_parts: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#") and header is None:
            continue
        if line.startswith(">"):
            if header is not None:
                break
            header = line[1:].strip() or "query"
            continue
        if header is None:
            return None, None
        seq_parts.append("".join(ch for ch in line if ch.isupper()))
    query = "".join(seq_parts)
    if header is None or not query:
        return None, None
    return header, query


def _bool(text: str) -> bool:
    low = str(text).strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise ValueError(f"expected a boolean, got {text!r}")


def _entries(request: Path) -> list[str]:
    """Names upstream will write one output directory per. Fail closed if a name is missing."""
    doc = json.loads(request.read_text())
    items = doc if isinstance(doc, list) else [doc]
    names = []
    for i, item in enumerate(items):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"]:
            raise ValueError(f"request entry {i} has no usable 'name'; upstream keys its output "
                             f"directories on that field, so the result could not be attributed")
        names.append(item["name"])
    if len(set(names)) != len(names):
        raise ValueError("request entry names are not unique; outputs would overwrite each other")
    return names


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--request", type=Path, required=True, help="Protenix input JSON")
    p.add_argument("--model-name", required=True, choices=sorted(REGISTERED))
    p.add_argument("--weights", type=Path, required=True, help="the one checkpoint for that model")
    p.add_argument("--common", type=Path, required=True, help="staged inference cache directory")
    p.add_argument("--msa-a3m", type=Path, default=None,
                   help="optional A3M for the single protein chain, as produced by af3-msa-"
                        "template-search. Injected as unpairedMsaPath, which is the field "
                        "protenix/data/msa/msa_featurizer.py opens.")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--seeds", required=True, help="comma separated, upstream -s")
    p.add_argument("--cycle", type=int, required=True)
    p.add_argument("--step", type=int, required=True)
    p.add_argument("--samples", type=int, required=True)
    p.add_argument("--use-msa", required=True)
    p.add_argument("--use-rna-msa", required=True)
    p.add_argument("--use-template", required=True)
    a = p.parse_args()

    reg = REGISTERED[a.model_name]
    use_msa, use_rna_msa, use_template = _bool(a.use_msa), _bool(a.use_rna_msa), _bool(a.use_template)
    if use_rna_msa and not use_msa:
        p.error("--use-rna-msa true requires --use-msa true: upstream's --use_msa false "
                "suppresses the RNA MSA features as well, so the combination is not honoured")

    size = a.weights.stat().st_size
    if size != reg["bytes"]:
        p.error(f"{a.model_name}: expected {reg['bytes']} bytes, found {size}")
    got = digest(a.weights)
    if got != reg["sha256"]:
        p.error(f"{a.model_name}: checkpoint bytes differ from the registered digest "
                f"({got} != {reg['sha256']})")
    missing = [c for c in CACHES if not (a.common / c).is_file()]
    if missing:
        p.error(f"staged inference caches absent, upstream would download them and a Job has no "
                f"network: {missing}")

    entries = _entries(a.request)

    # An MSA reaches Protenix as a path inside the request, so the request is rewritten rather
    # than the flag being passed: upstream reads c["unpairedMsaPath"] per chain. Done in the
    # staged copy so the declared input artefact is never modified in place.
    request_path = a.request
    msa_injected = []
    if a.msa_a3m is not None:
        if not a.msa_a3m.is_file():
            p.error(f"--msa-a3m {a.msa_a3m} is absent")
        if not use_msa:
            p.error("an MSA was supplied but --use-msa is false; upstream would read the file "
                    "and then drop the features, which reads as a successful MSA run that used "
                    "none. Pass --use-msa true, or do not supply the file")
        raw_a3m_text = a.msa_a3m.read_text(encoding="utf-8", errors="replace")
        norm_a3m_text = raw_a3m_text.replace("\x00", "").replace("\r\n", "\n")
        raw_a3m_sha256 = digest(a.msa_a3m)
        norm_a3m_sha256 = sha256_text(norm_a3m_text)
        a3m_header, a3m_query = parse_a3m_query(norm_a3m_text)
        if a3m_header is None or a3m_query is None:
            p.error(f"--msa-a3m {a.msa_a3m} is malformed or empty A3M (missing '>' header or query sequence)")
        a3m_query_sha = sha256_text(a3m_query)
        depth = sum(1 for line in norm_a3m_text.splitlines() if line.startswith(">"))
        doc = json.loads(a.request.read_text())
        items = doc if isinstance(doc, list) else [doc]
        for item in items:
            for chain in item.get("sequences", []):
                kind = next(iter(chain))
                if kind != "proteinChain":
                    continue
                chain_seq = (chain[kind].get("sequence") or "").strip().upper()
                if chain_seq != a3m_query:
                    p.error(
                        f"--msa-a3m query sequence mismatch for entry {item.get('name')!r}: "
                        f"a3m query ({len(a3m_query)} aa, sha256={a3m_query_sha[:12]}) != "
                        f"request proteinChain ({len(chain_seq)} aa, sha256={sha256_text(chain_seq)[:12]})"
                    )
                chain[kind]["unpairedMsaPath"] = str(a.msa_a3m.resolve())
                msa_injected.append({
                    "entry": item.get("name"),
                    "chain_kind": kind,
                    "a3m": str(a.msa_a3m),
                    "a3m_sha256": raw_a3m_sha256,
                    "normalized_msa_sha256": norm_a3m_sha256,
                    "query_header": a3m_header,
                    "query_sequence_length": len(a3m_query),
                    "query_sequence_sha256": a3m_query_sha,
                    "query_matches_request": True,
                    "depth": depth,
                    "counting": {
                        "includes_query": True,
                        "deduplicated": "upstream_af3_data_pipeline",
                        "truncated": False,
                    },
                })
        if not msa_injected:
            p.error("--msa-a3m was supplied but the request has no proteinChain to attach it to")
    seeds = [s.strip() for s in str(a.seeds).split(",") if s.strip()]
    if not seeds:
        p.error("--seeds must name at least one seed")

    a.out.mkdir(parents=True, exist_ok=True)
    cli = Path(sys.executable).parent / "protenix"
    if not cli.is_file():
        p.error(f"no protenix CLI beside the interpreter at {cli}")

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        root = work / "protenix-root"
        (root / "checkpoint").mkdir(parents=True)
        # Exactly one checkpoint, under the requested name: a wrong name finds nothing.
        (root / "checkpoint" / f"{a.model_name}.pt").symlink_to(a.weights.resolve())
        (root / "common").symlink_to(a.common.resolve())
        if msa_injected:
            request_path = work / "request-with-msa.json"
            request_path.write_text(json.dumps(items if isinstance(doc, list) else doc, indent=2))

        result = work / "predictions"
        cmd = [str(cli), "pred",
               "-i", str(request_path),
               "-o", str(result),
               "-s", ",".join(seeds),
               "-c", str(a.cycle),
               "-p", str(a.step),
               "-e", str(a.samples),
               "-n", a.model_name,
               "--use_msa", "true" if use_msa else "false",
               "--use_rna_msa", "true" if use_rna_msa else "false",
               "--use_template", "true" if use_template else "false"]
        env = dict(os.environ, PROTENIX_ROOT_DIR=str(root), NUMPY_MADVISE_HUGEPAGE="0")
        log = a.out / "upstream-run.log"
        with log.open("w") as sink:
            run = subprocess.run(cmd, stdout=sink, stderr=subprocess.STDOUT, env=env, check=False)

        text = log.read_text(errors="replace")
        # The staged root is the whole point: if upstream still downloaded, staging failed.
        downloads = [ln for ln in text.splitlines() if "Downloading" in ln]

        predictions = []
        for cif in sorted(result.rglob("*_sample_*.cif")):
            m = SAMPLE_CIF.match(cif.name)
            if not m:
                continue
            seed_dir = cif.parent.parent.name          # seed_<seed>
            entry = m.group("entry")
            rank = int(m.group("rank"))
            conf_path = cif.with_name(f"{entry}_summary_confidence_sample_{rank}.json")
            conf = json.loads(conf_path.read_text()) if conf_path.is_file() else {}
            rel = Path("structures") / entry / seed_dir / cif.name
            target = a.out / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(cif.read_bytes())
            if conf_path.is_file():
                conf_target = a.out / entry / seed_dir / conf_path.name
                conf_target.parent.mkdir(parents=True, exist_ok=True)
                conf_target.write_bytes(conf_path.read_bytes())
            predictions.append({
                "entry": entry,
                "seed": seed_dir.removeprefix("seed_"),
                # sample_<k> is a RANK by ranking score, not the order of generation.
                "rank": rank,
                "cif": str(rel),
                "cif_sha256": digest(target),
                "bytes": target.stat().st_size,
                "confidence_present": conf_path.is_file(),
                "plddt": conf.get("plddt"),
                "ptm": conf.get("ptm"),
                "iptm": conf.get("iptm"),
                "gpde": conf.get("gpde"),
            })

    predicted = sorted({row["entry"] for row in predictions})
    unpredicted = [e for e in entries if e not in predicted]
    plddts = [row["plddt"] for row in predictions if isinstance(row["plddt"], (int, float))]

    identity = subprocess.check_output(
        [sys.executable, "-I", "-c",
         "import sys, json, torch; print(json.dumps({'python': sys.version.split()[0], "
         "'torch': torch.__version__, 'torch_cuda': torch.version.cuda}))"], text=True)

    record = {
        "schema": SCHEMA,
        "model_name": a.model_name,
        "model_params": reg["params"],
        "training_data_cutoff": reg["training_cutoff"],
        "weights": {"file": a.weights.name, "sha256": reg["sha256"], "bytes": reg["bytes"],
                    "digest_basis": "observation of the bytes on this host, confirmed correct by "
                                    "the operator; the upstream URL answers 403 through this "
                                    "host's proxy, so this is not the upstream's own claim"},
        "request_sha256": digest(a.request),
        "settings": {"seeds": seeds, "cycle": a.cycle, "step": a.step, "samples": a.samples,
                     "use_msa": use_msa, "use_rna_msa": use_rna_msa, "use_template": use_template},
        "msa": "on" if use_msa else "off",
        "msa_supplied": msa_injected,
        # Upstream prints the assembled MSA depth per run. With use_msa false it is 1, the
        # query alone, so this is the number that says whether a supplied MSA was actually
        # featurised rather than merely referenced.
        "n_msa_reported": sorted({int(m.group(1)) for m in
                                  re.finditer(r"N_msa[^0-9]{0,12}(\d+)", text)}),
        "environment": json.loads(identity),
        "offline": {"downloads_attempted": len(downloads)},
        "predictions": predictions,
        "best": {"plddt": max(plddts) if plddts else None},
        "denominators": {
            "entries_requested": len(entries),
            "entries_predicted": len(predicted),
            "predictions_written": len(predictions),
            "predictions_expected": len(entries) * len(seeds) * a.samples,
        },
        "limitations": "An independent prediction, not experimental evidence. MSA is "
                       f"{'on' if use_msa else 'off'} for this run. The training data cutoff is "
                       f"{reg['training_cutoff']}, so agreement with a target deposited after "
                       "that date is not a memorised answer, and disagreement with one deposited "
                       "before it is not necessarily a model failure.",
    }
    (a.out / "inference.json").write_text(json.dumps(record, indent=2) + "\n")

    # Verdict. Upstream's exit code alone is not sufficient: it swallows a failed entry.
    problems = []
    if run.returncode != 0:
        problems.append(f"upstream exited {run.returncode}")
    if downloads:
        problems.append(f"upstream attempted {len(downloads)} download(s); staging did not take effect")
    if unpredicted:
        problems.append(f"no prediction for requested entries {unpredicted}")
    if not predictions:
        problems.append("no prediction written")
    if problems:
        print("protenix_fold failed: " + "; ".join(problems), file=sys.stderr)
        print(text[-2000:], file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
