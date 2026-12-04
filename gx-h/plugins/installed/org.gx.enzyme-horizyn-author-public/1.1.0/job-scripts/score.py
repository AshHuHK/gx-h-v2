"""Run pinned native Horizyn scientific implementations under the V6 Job owner."""
import argparse
import csv
import hashlib
import itertools
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import time
from contextlib import contextmanager
from threading import Event, Thread, get_ident

AUTHOR_FASTA_SHA256 = "9030b850b18485ea877217487bbf4c5e6875d10ca1494bb2c17ed37c8e9d54e8"


@contextmanager
def phase(name):
    started = time.monotonic()
    def emit(event, **details):
        print(json.dumps({"stage": name, "event": event, "elapsed_seconds": round(time.monotonic()-started, 3),
                          **details}), file=sys.stderr, flush=True)
    emit("started")
    # The pinned author scorer is external. Sample its current frame without changing its calculation.
    done = Event()
    thread_id = get_ident()
    def sample():
        while not done.wait(15):
            frame = sys._current_frames().get(thread_id)
            if frame is not None:
                emit("running", file=Path(frame.f_code.co_filename).name,
                     function=frame.f_code.co_name, line=frame.f_lineno)
    observer = Thread(target=sample, daemon=True) if name == "native_scoring" else None
    if observer:
        observer.start()
    try:
        yield
    except BaseException:
        emit("interrupted")
        raise
    else:
        emit("finished")
    finally:
        done.set()
        if observer:
            observer.join()


def author_hits(ranking, fasta_path, top_k):
    from adapters.scientific.enzyme_horizyn_yeast.select_panel import fasta

    with ranking.open(encoding="ascii") as handle:
        hits = [{"rank": int(row["rank"]), "accession": row["accession"], "score": float(row["score"])}
                for row in itertools.islice(csv.DictReader(handle, delimiter="\t"), top_k)]
    if not hits:
        raise ValueError("No ranked proteins were produced by the author search")
    selected = {row["accession"]: row for row in hits}
    with fasta_path.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != AUTHOR_FASTA_SHA256:
            raise ValueError("The protein FASTA differs from the published Horizyn pool.")
    for title, sequence in fasta(fasta_path):
        accession = title.split()[0]
        if accession in selected:
            row = selected.pop(accession)
            row["sequence_sha256"] = hashlib.sha256(sequence.encode("ascii")).hexdigest()
            row["length"] = len(sequence)
        if not selected:
            break
    if selected:
        raise ValueError(f"Ranked accessions absent from the author FASTA: {sorted(selected)[:10]}")
    return hits


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pool-name", choices=("s288c", "horizyn_author"), required=True)
    for name in ("query", "contract", "native-entry", "targets", "source", "config", "checkpoint",
                 "author-fasta", "out-dir"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("pool", "encoder-python", "prott5-config"):
        parser.add_argument("--" + name, type=Path)
    args = parser.parse_args()
    # Import the same verified scorers and identity checks used by the original CPU Jobs.
    sys.path.insert(0, str(args.native_entry.resolve().parents[3]))
    with phase("validate_input"):
        check = runpy.run_path(str(args.contract))["normalize"]
        request = check(json.loads(args.query.read_bytes()), args.pool_name)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.out_dir) as scratch:
        scratch = Path(scratch)
        os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", CUDA_VISIBLE_DEVICES="",
                          MPLBACKEND="Agg", MPLCONFIGDIR=str(scratch / "matplotlib"))
        args.query = scratch / "query.json"
        args.query.write_text(json.dumps(request), encoding="utf-8")
        with phase("load_native_adapter"):
            if args.pool_name == "s288c":
                from adapters.scientific.enzyme_horizyn_selected.entry import run
                from adapters.scientific.enzyme_horizyn_selected_v2.adapter import parse
                args.prott5_dir = args.prott5_config.parent
            else:
                from adapters.scientific.enzyme_horizyn.entry import run
                from adapters.scientific.enzyme_horizyn.adapter import parse
        with phase("native_scoring"):
            run(args)
        with phase("verify_and_publish_ranking"):
            report = parse({"out_dir": args.out_dir, "inputs": {"query": args.query}})["report"]
            if args.pool_name == "horizyn_author":
                report["ranking"] = author_hits(args.out_dir / "ranked.tsv", args.author_fasta, report["top_k"])
                report["pool_sha256"] = AUTHOR_FASTA_SHA256
                selection = {"rhea_id": report["reaction"]["lr"], "source_pool": args.pool_name,
                             "accessions": [row["accession"] for row in report["ranking"]],
                             "top_k": report["top_k"]}
                (args.out_dir / "selected-query.json").write_text(json.dumps(selection, indent=2) + "\n",
                                                                   encoding="utf-8")
            report["source_pool"] = args.pool_name
            report["best_score"] = report["ranking"][0]["score"]
            (args.out_dir / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n",
                                                      encoding="utf-8")


if __name__ == "__main__":
    main()
