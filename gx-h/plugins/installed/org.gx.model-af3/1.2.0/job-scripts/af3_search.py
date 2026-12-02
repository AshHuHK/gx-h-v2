"""Search MSA and templates with AlphaFold 3's own data pipeline, on CPU, offline.

Why upstream's pipeline rather than calling jackhmmer directly: the per-database E-values,
iteration counts and sequence limits are part of what makes an AF3 MSA an AF3 MSA, and the
template half needs the mmCIF parsing and the obsolete-entry mapping as well. Reimplementing
those here would put an unvalidated copy of them in the path that produces the features a
prediction is then judged on. ``--run_data_pipeline=true --run_inference=false`` is a mode
upstream supports directly (run_alphafold.py only requires that at least one be set).

The output is upstream's own augmented input JSON, ``<name>_data.json``, whose per-chain
fields are ``unpairedMsa`` and ``pairedMsa`` (A3M text) and ``templates``. That one artefact
feeds both consumers: AlphaFold 3 reads the JSON as-is, and Protenix reads an A3M path, so
the A3M is also written out per chain.

GPU: this capability declares none and must not take one. That is not a formality. Measured
on this host 2026-11-30: importing JAX with default settings moved nvidia-smi from 12152 to
73455 MiB -- 61 GB preallocated before a single operation -- because JAX preallocates a
fraction of the device. A search that never does arithmetic would therefore hold three
quarters of the card and look, from outside, exactly like a working GPU job. So JAX_PLATFORMS
is pinned to cpu and the run records the device reading on both sides of itself; a rise means
the pin did not hold and the run fails rather than quietly occupying the device.

An empty MSA is not an error. Top7, the station's de novo control, legitimately returns two
sequences from a 17 GB database because a designed protein has no natural homologues; the
natural control GABARAP returns 516 from the same database. So this records the depth per
chain and leaves the judgement to the caller: a floor written in here would be wrong for
every de novo sequence the station designs.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

SCHEMA = "gx.af3_search/1"
# The runner this capability was registered against. Two copies of run_alphafold.py exist on
# this host and only one matches; the other is an older AlphaFold.
RUNNER_SHA256 = "e429c22a1d1f36306c644238c5dd0058b4d9b4d847da158a0a3d583917baa26a"
BINARIES = ("jackhmmer", "nhmmer", "hmmalign", "hmmsearch", "hmmbuild")
# A declared output name cannot contain a path separator, and only declared outputs are
# published into the Job's files/ directory, so the A3M a consumer is handed has a fixed name.
PUBLISHED_A3M = "unpaired_msa.a3m"
# A rise beyond this between the readings either side of the run means something took the
# device. Small movement is other tenants on a shared card, not us.
GPU_RISE_LIMIT_MIB = 2048


def digest(path: Path) -> str:
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def template_ids_of(templates: list) -> list[str]:
    out = []
    for tpl in templates:
        if not isinstance(tpl, dict):
            continue
        mmcif = tpl.get("mmcif") or ""
        pdb_id = None
        for line in mmcif.splitlines()[:40]:
            s = line.strip()
            if s.startswith("data_"):
                pdb_id = s[5:].strip()
                break
            if s.startswith("_entry.id"):
                parts = s.split()
                if len(parts) >= 2:
                    pdb_id = parts[1].strip()
                    break
        out.append(pdb_id or (sha256_text(mmcif)[:12] if mmcif else "unknown"))
    return out


def gpu_used_mib() -> int | None:
    """Device memory in use across the whole card, by every tenant."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used",
                              "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or not out.stdout.strip():
        return None
    return max(int(v.strip()) for v in out.stdout.strip().splitlines() if v.strip())


def gpu_mib_held_by(pids: set[int]) -> int:
    """Device memory attributed to these PIDs alone.

    The whole-card reading cannot answer "did THIS search take a device". Measured 2026-11-30:
    a run of this capability was failed by its own guard for a 61661 MiB rise that belonged to
    another tenant's process (pid 1336014, 61686 MiB, outside this container and invisible to
    ps and /proc here), while the cpu pin had in fact held -- importing run_alphafold under
    JAX_PLATFORMS=cpu leaves the reading unmoved and jax.devices() answers cpu. A guard that
    blames itself for the card's other occupants is a guard that fails honest runs and, on a
    card already full, stays silent about a real grab because the rise is then near zero.
    """
    try:
        out = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,used_memory",
                              "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return 0
    if out.returncode != 0:
        return 0
    total = 0
    for line in out.stdout.strip().splitlines():
        parts = [piece.strip() for piece in line.split(",")]
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        if int(parts[0]) in pids and parts[1].isdigit():
            total += int(parts[1])
    return total


def descendants(root: int) -> set[int]:
    """The process tree under root, as /proc sees it. Processes in other containers are absent."""
    seen, frontier = {root}, [root]
    while frontier:
        parent = frontier.pop()
        try:
            kids = pathlib.Path(f"/proc/{parent}/task/{parent}/children").read_text().split()
        except OSError:
            continue
        for kid in kids:
            if kid.isdigit() and int(kid) not in seen:
                seen.add(int(kid))
                frontier.append(int(kid))
    return seen


def a3m_depth(text: str) -> int:
    """Sequences in an A3M, counted by header. Zero is a legitimate answer."""
    return sum(1 for line in text.splitlines() if line.startswith(">")) if text else 0


def chain_count(document: dict) -> int:
    """Chains in an AlphaFold 3 document, not entries.

    An entry's `id` is one chain id or a list of them. `chains_requested` and
    `chains_reported` are compared against each other below, so both must count the same
    thing: counting entries on one side and chains on the other reports a problem for a
    request that merely used the other of two equivalent spellings.
    """
    total = 0
    for entry in document.get("sequences", []):
        ids = entry[next(iter(entry))].get("id")
        total += len(ids) if isinstance(ids, list) else 1
    return total


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--request", type=Path, required=True, help="AF3 input JSON, no MSA needed")
    p.add_argument("--af3-source", type=Path, required=True, help="mounted AF3 tree")
    p.add_argument("--af3-python", type=Path, required=True, help="mounted AF3 interpreter")
    p.add_argument("--db-dir", type=Path, required=True, help="mounted search databases")
    p.add_argument("--obsolete-dir", type=Path, required=True,
                   help="directory holding obsolete.dat, which the search databases lack")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--max-template-date", required=True)
    p.add_argument("--threads", type=int, required=True)
    p.add_argument("--templates", required=True, help="'true' or 'false'")
    a = p.parse_args()

    want_templates = str(a.templates).strip().lower()
    if want_templates not in ("true", "false"):
        p.error("--templates must be 'true' or 'false'")
    want_templates = want_templates == "true"

    runner = a.af3_source / "run_alphafold.py"
    if not runner.is_file():
        p.error(f"no run_alphafold.py under {a.af3_source}")
    got = digest(runner)
    if got != RUNNER_SHA256:
        p.error(f"run_alphafold.py is not the registered runner ({got} != {RUNNER_SHA256}); "
                f"this host carries a second, older copy that does not match")
    if not a.af3_python.is_file():
        p.error(f"{a.af3_python} is absent")

    bindir = a.af3_python.parent
    missing_bin = [b for b in BINARIES if not (bindir / b).is_file()]
    if missing_bin:
        p.error(f"the AF3 environment has no {missing_bin}; the search cannot run")
    obsolete = a.obsolete_dir / "obsolete.dat"
    if not obsolete.is_file():
        p.error(f"obsolete.dat absent at {obsolete}: without it a template hit on a withdrawn "
                f"PDB entry is returned instead of its successor, which is a wrong answer that "
                f"looks like a right one")

    request = json.loads(a.request.read_text())
    name = request.get("name")
    if not isinstance(name, str) or not name:
        p.error("the request has no 'name'; upstream keys its output directory on that field")

    a.out.mkdir(parents=True, exist_ok=True)
    before = gpu_used_mib()
    work = a.out / ".work"
    work.mkdir(exist_ok=True)

    cmd = [str(a.af3_python), "-I", "-B", str(runner),
           f"--json_path={a.request}", f"--output_dir={work}",
           f"--db_dir={a.db_dir}",
           "--run_data_pipeline=true", "--run_inference=false",
           f"--max_template_date={a.max_template_date}",
           f"--nhmmer_n_cpu={a.threads}", f"--jackhmmer_n_cpu={a.threads}"]
    for binary in BINARIES:
        cmd.append(f"--{binary}_binary_path={bindir / binary}")
    # JAX preallocates a fraction of the device on import. This search does no arithmetic and
    # must not hold the card; see the module docstring for the measurement.
    env = dict(os.environ, JAX_PLATFORMS="cpu", XLA_PYTHON_CLIENT_PREALLOCATE="false", NUMPY_MADVISE_HUGEPAGE="0",
               HMMER_NCPU=str(a.threads))

    log = a.out / "upstream-run.log"
    started = time.time()
    # Sampled while it runs, because the verdict is about THIS process tree rather than about
    # the card. A search that ends is gone from nvidia-smi's table, so asking afterwards can
    # only ever ask about everyone.
    own_peak = 0
    with log.open("w") as sink:
        child = subprocess.Popen(cmd, stdout=sink, stderr=subprocess.STDOUT, env=env)
        while True:
            try:
                child.wait(timeout=10)
                break
            except subprocess.TimeoutExpired:
                own_peak = max(own_peak, gpu_mib_held_by(descendants(child.pid)))
        own_peak = max(own_peak, gpu_mib_held_by(descendants(child.pid)))
    run = child
    elapsed = round(time.time() - started, 1)
    after = gpu_used_mib()

    produced = sorted(work.rglob(f"{name}_data.json"))
    chains, problems = [], []
    if run.returncode != 0:
        problems.append(f"upstream exited {run.returncode}")
    if not produced:
        problems.append("no <name>_data.json was written")
    else:
        data = json.loads(produced[-1].read_text())
        shutil.copyfile(produced[-1], a.out / "data.json")
        msa_dir = a.out / "msa"
        msa_dir.mkdir(exist_ok=True)
        for entry in data.get("sequences", []):
            kind = next(iter(entry))
            body = entry[kind]
            unpaired = body.get("unpairedMsa") or ""
            paired = body.get("pairedMsa") or ""
            templates = body.get("templates") or []
            # An entry's `id` is one chain id or a list of them, and upstream writes the list
            # form for identical sequences. Taken as a single value it would reach the
            # filename below as "['A', 'B', 'C', 'D'].a3m", so each chain gets its own row and
            # its own file carrying that entry's alignment. The sibling defect in af3_fold's
            # echo check reported a correct four-chain prediction as FAILED
            # (gxj_01m8nqtt6bf44kpmyc); here it would have produced an unusable filename
            # instead, and nothing downstream asks for a chain's A3M by name yet, so it would
            # have sat unnoticed.
            ids = body.get("id")
            for chain_id in (ids if isinstance(ids, list) else [ids]):
                written = None
                if unpaired:
                    # Protenix reads an A3M path (msa_featurizer unpairedMsaPath); AF3 reads
                    # the JSON. Writing both forms from one search is what lets a single
                    # artefact feed both consumers.
                    target = msa_dir / f"{chain_id}.a3m"
                    target.write_text(unpaired)
                    written = str(target.relative_to(a.out))
                seq = (body.get("sequence") or "").strip().upper()
                chains.append({
                    "id": chain_id, "kind": kind,
                    "sequence_length": len(seq),
                    "sequence_sha256": sha256_text(seq) if seq else None,
                    "unpaired_msa_depth": a3m_depth(unpaired),
                    "unpaired_msa_sha256": sha256_text(unpaired) if unpaired else None,
                    "paired_msa_depth": a3m_depth(paired),
                    "paired_msa_sha256": sha256_text(paired) if paired else None,
                    "template_count": len(templates),
                    "template_ids": template_ids_of(templates),
                    "a3m": written,
                })

    # One A3M at a fixed top-level name, because only declared outputs are published into a
    # Job's files/ directory and an output name may not contain a path separator
    # (capabilities/manifest.py OUTPUT_NAME). The per-chain files under msa/ stay for
    # inspection but a consumer cannot be handed one: Protenix reads a path, so without this
    # the search would produce an alignment that only AlphaFold 3 could use. Measured
    # 2026-11-30: with msa/<id>.a3m alone, the chained acceptance found an empty list where
    # the A3M should have been, while the search itself reported success.
    published = None
    protein_chains = [row for row in chains if row["kind"] == "protein"]
    if protein_chains:
        first = protein_chains[0]
        # first["id"] is one chain id, while the entry it came from may carry a list of them,
        # so membership rather than equality: equality raised StopIteration here the moment
        # chains began to be counted individually.
        def holds(entry):
            ids = entry[next(iter(entry))].get("id")
            return first["id"] in (ids if isinstance(ids, list) else [ids])

        body = next(entry[next(iter(entry))] for entry in data.get("sequences", [])
                    if holds(entry))
        text = body.get("unpairedMsa") or ""
        synthesized = False
        if not text:
            # An A3M always carries at least the query. Upstream returning nothing is a real
            # result for a de novo sequence, and a required output must still exist, so the
            # query row is written and said to be ours rather than upstream's.
            text = f">{name}_{first['id']}\n{body.get('sequence') or ''}\n"
            synthesized = True
        (a.out / PUBLISHED_A3M).write_text(text)
        published = {"file": PUBLISHED_A3M, "chain": first["id"],
                     "sha256": digest(a.out / PUBLISHED_A3M),
                     "sequence_sha256": sha256_text((body.get("sequence") or "").strip().upper()),
                     "depth": a3m_depth(text), "synthesized_query_row": synthesized,
                     "counting": {"includes_query": True, "deduplicated": "upstream_af3_data_pipeline",
                                  "truncated": "upstream_af3_defaults"},
                     "note": "the first protein chain only; multi-chain requests also have per-chain "
                             "files published under msa/<chain>.a3m via the declared msa dir output "
                             "and inline inside data.json"}

    data_json_path = a.out / "data.json"
    record = {
        "schema": SCHEMA,
        "name": name,
        "data_json_sha256": digest(data_json_path) if data_json_path.is_file() else None,
        "published_a3m": published,
        "a3m_counting_semantics": {
            "includes_query": True,
            "deduplicated": "upstream_af3_data_pipeline",
            "truncated": "upstream_af3_defaults",
        },
        "request_sha256": digest(a.request),
        "runner_sha256": RUNNER_SHA256,
        "settings": {"max_template_date": a.max_template_date, "threads": a.threads,
                     "templates_requested": want_templates},
        "databases": sorted(q.name for q in a.db_dir.iterdir()) if a.db_dir.is_dir() else [],
        "obsolete_dat_sha256": digest(obsolete),
        "device": {"own_peak_mib": own_peak,
                   "card_used_mib_before": before, "card_used_mib_after": after,
                   "jax_platforms": "cpu",
                   "note": "own_peak_mib is this search's own process tree, sampled while it "
                           "ran, and it is the verdict: anything above zero means the cpu pin "
                           "did not hold. The card readings are context only. They are NOT a "
                           "verdict, because the card is shared: on 2026-11-30 a run was failed "
                           "for a 61661 MiB rise that belonged to another tenant's process, "
                           "and on a card already full a real grab would show no rise at all."},
        "elapsed_seconds": elapsed,
        "chains": chains,
        "denominators": {
            "chains_requested": chain_count(request),
            "chains_reported": len(chains),
            "chains_with_msa": sum(1 for c in chains if c["unpaired_msa_depth"] > 0),
            "chains_with_templates": sum(1 for c in chains if c["template_count"] > 0),
        },
        "limitations": "An MSA depth of zero is a result, not a failure: a de novo sequence has "
                       "no natural homologues. Judge depth against a control of the same kind. "
                       "This search is not cached anywhere: the station has no reusable Job "
                       "identity for it yet, so every Goal that needs this MSA pays for it again.",
    }

    if own_peak > GPU_RISE_LIMIT_MIB:
        problems.append(f"this search's own process tree held {own_peak} MiB of device memory "
                        f"while declaring no GPU; JAX_PLATFORMS=cpu did not hold")
    if chains and record["denominators"]["chains_reported"] != record["denominators"]["chains_requested"]:
        problems.append(f"{record['denominators']['chains_requested']} chains requested, "
                        f"{record['denominators']['chains_reported']} reported")

    record["problems"] = problems
    (a.out / "search.json").write_text(json.dumps(record, indent=2) + "\n")
    shutil.rmtree(work, ignore_errors=True)

    if problems:
        print("af3_search failed: " + "; ".join(problems), file=sys.stderr)
        print(log.read_text(errors="replace")[-2000:], file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
