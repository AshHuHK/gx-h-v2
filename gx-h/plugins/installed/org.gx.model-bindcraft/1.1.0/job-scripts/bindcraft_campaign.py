#!/usr/bin/env python
"""Run a bounded BindCraft binder-design campaign against any supplied target.

BindCraft is a campaign, not a single prediction: it loops, generating hallucination
trajectories until enough designs pass its filters. Two measured properties of that loop
decide how it has to be driven from a Job, and both are silent when ignored.

It has no bound on attempts. ``max_trajectories`` reads like one, but
``generic_utils.check_n_trajectories`` counts PDBs in ``Trajectory/Relaxed`` -- trajectories
that got far enough to be relaxed -- and compares that to the setting. A configuration too
weak to produce a relaxable trajectory never increments it, so the loop runs forever. Measured
here: with ``max_trajectories: 1`` and 20 soft iterations, fourteen trajectories ran, every one
triaged into ``Clashing`` or ``LowConfidence``, and the run ended only on the wall clock. The
Job's own wall budget is therefore the real bound, and a timeout with nothing accepted is a
legitimate outcome this script reports rather than an error it hides.

A plotting nicety can take the campaign down. ``save_design_animations`` defaults to true and
renders the trajectory to MP4 through ffmpeg inside ``binder_hallucination``; when that fails
the exception propagates and kills an otherwise healthy run. Measured: a first attempt died at
``colabdesign_utils.py:229`` after the pipeline had already produced its structure. The three
plot and animation switches are forced off here.

What this script does not do is report a design it did not get. Attempts, relaxable
trajectories, MPNN designs and accepted designs are four separate counts, so "ran and produced
nothing" cannot read as success, and a short campaign reads as a short campaign.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import tempfile
import shutil
import signal
import subprocess

# Forced off regardless of the preset: a failure in any of these ends the campaign.
PLOTTING_OFF = {"save_design_animations": False, "save_design_trajectory_plots": False,
                "save_trajectory_pickle": False}


def digest(path: Path) -> str:
    out = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            out.update(chunk)
    return out.hexdigest()


def target_chain_and_hotspots(spec: dict) -> tuple[str, str, list[int]]:
    """The target chain and its hotspots, in the comma-separated form BindCraft reads."""
    entities = spec.get("entities") or []
    named = [entity.get("chain") for entity in entities
             if entity.get("role") in ("target", "receptor", "scaffold")]
    named = [chain for chain in named if isinstance(chain, str) and chain]
    if len(named) != 1:
        raise SystemExit(f"the TargetSpec must name exactly one target chain; it names {named}. "
                         "BindCraft takes a single chain string and would otherwise design "
                         "against a different surface than the one requested.")
    chain = named[0]
    residues: list[int] = []
    for entry in spec.get("hotspot_residues") or []:
        number = entry.get("residue_number") if isinstance(entry, dict) else entry
        where = entry.get("chain", chain) if isinstance(entry, dict) else chain
        if not isinstance(number, int) or isinstance(number, bool):
            raise SystemExit(f"hotspot residue_number must be an integer, got {number!r}")
        if where != chain:
            raise SystemExit(f"hotspot names chain {where}, not the target chain {chain}; "
                             "BindCraft's hotspot string carries no chain, so this would be "
                             "silently applied to the target chain instead")
        residues.append(number)
    return chain, ",".join(str(number) for number in sorted(set(residues))), sorted(set(residues))


def count_pdbs(directory: Path) -> int:
    if not directory.is_dir():
        return 0
    return len([name for name in os.listdir(directory)
                if name.endswith(".pdb") and not name.startswith(".")])


def csv_rows(path: Path) -> int:
    if not path.is_file():
        return 0
    with path.open(newline="", encoding="utf-8", errors="replace") as handle:
        return max(0, sum(1 for _ in csv.reader(handle)) - 1)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--bindcraft", required=True, type=Path)
    ap.add_argument("--library-path", required=True, type=Path)
    ap.add_argument("--preset", required=True)
    ap.add_argument("--filter-set", required=True)
    ap.add_argument("--binder-length-min", required=True, type=int)
    ap.add_argument("--binder-length-max", required=True, type=int)
    ap.add_argument("--number-of-final-designs", required=True, type=int)
    ap.add_argument("--max-trajectories", required=True, type=int)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    (out / "campaign").mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    chain, hotspot_string, hotspots = target_chain_and_hotspots(spec)

    root = args.bindcraft
    preset = root / "settings_advanced" / f"{args.preset}.json"
    filters = root / "settings_filters" / f"{args.filter_set}_filters.json"
    dalphaball = root / "functions/DAlphaBall.gcc"
    for needed in (preset, filters, dalphaball, root / "bindcraft.py", root / "params"):
        if not needed.exists():
            raise SystemExit(f"required upstream file is missing: {needed}")

    library = args.library_path.resolve()
    if not (library / "libgfortran.so.5").exists():
        raise SystemExit(f"{library} does not hold libgfortran.so.5, which DAlphaBall.gcc "
                         "links; without it Rosetta scoring dies mid-campaign")

    advanced = json.loads(preset.read_text(encoding="utf-8"))
    advanced.update(PLOTTING_OFF)
    advanced["max_trajectories"] = args.max_trajectories
    advanced["dalphaball_path"] = str(dalphaball)
    advanced["dssp_path"] = str(root / "functions/dssp")
    advanced_path = out / "advanced.json"
    advanced_path.write_text(json.dumps(advanced, indent=2), encoding="utf-8")

    # BindCraft reads a PDB. A structure supplied as mmCIF is converted through the same
    # reader the campaign itself uses, rather than by a text transform of its own.
    starting = args.structure
    if starting.suffix.lower() in (".cif", ".mmcif"):
        converted = out / "target.pdb"
        convert = subprocess.run(
            [os.environ.get("GX_BINDCRAFT_PYTHON", "python"), "-c",
             "import sys,pyrosetta as pr;pr.init('-mute all -ignore_unrecognized_res');"
             "pr.pose_from_file(sys.argv[1]).dump_pdb(sys.argv[2])",
             str(starting), str(converted)],
            capture_output=True, text=True,
            env={**os.environ, "LD_LIBRARY_PATH": str(library)}, timeout=900)
        if convert.returncode or not converted.is_file():
            raise SystemExit(f"could not convert {starting.name} to PDB: {convert.stderr[-400:]}")
        starting = converted

    target = {"design_path": str(out / "campaign") + "/",
              "binder_name": spec.get("target_id") or "binder",
              "starting_pdb": str(starting.resolve()), "chains": chain,
              "target_hotspot_residues": hotspot_string,
              "lengths": [args.binder_length_min, args.binder_length_max],
              "number_of_final_designs": args.number_of_final_designs}
    target_path = out / "target.json"
    target_path.write_text(json.dumps(target, indent=2), encoding="utf-8")


    # A short TMPDIR for the child, and this is not housekeeping. torch's DataLoader talks to
    # its workers over Unix domain sockets bounded by sun_path at 108 bytes and derives that
    # path from the temporary directory. A Job's staging directory is long by construction --
    # session, run, job and attempt all appear in it, about 250 characters -- so the workers
    # die at startup with "OSError: AF_UNIX path too long". They die silently as far as the run
    # is concerned: the DataLoader then retries until something kills it, which cost two RFD4
    # Jobs 914 and 1218 seconds recorded only as a wall-clock kill with no exit code. Measured
    # against that, the same work started from a short path finished in 65 seconds.
    ipc = Path(tempfile.mkdtemp(prefix="gxbc-", dir=os.environ.get("GX_SHORT_TMPDIR", "/tmp")))
    if len(str(ipc)) > 70:
        raise SystemExit(
            f"the IPC directory {ipc} is {len(str(ipc))} characters, leaving too little of the "
            "108-byte AF_UNIX limit for torch's DataLoader socket names. Set GX_SHORT_TMPDIR.")
    env = {**os.environ,
           "LD_LIBRARY_PATH": os.pathsep.join(
               [str(library)] + ([os.environ["LD_LIBRARY_PATH"]]
                                 if os.environ.get("LD_LIBRARY_PATH") else []))}
    env["TMPDIR"] = str(ipc)
    log = out / "upstream-run.log"
    argv = [os.environ.get("GX_BINDCRAFT_PYTHON", "python"), "-u", "bindcraft.py",
            "--settings", str(target_path), "--advanced", str(advanced_path),
            "--filters", str(filters)]
    # Internal soft deadline strictly inside the 1800 s manifest wall clock so that a
    # slow or clashing trajectory streak stops cleanly with 300 s of headroom to collect
    # trajectories, publish any Accepted structures, and write candidate-cohort.json with
    # bounded_by="the Job's wall clock" rather than being hard-killed with no cohort.
    soft_wall_seconds = int(os.environ.get("GX_BINDCRAFT_SOFT_WALL_SECONDS", "1500"))
    soft_timed_out = False
    with log.open("w", encoding="utf-8") as handle:
        handle.write(" ".join(argv) + "\n\n")
        handle.flush()
        proc = subprocess.Popen(
            argv, stdout=handle, stderr=subprocess.STDOUT, env=env, cwd=root,
            start_new_session=True,
        )
        try:
            code = proc.wait(timeout=soft_wall_seconds if soft_wall_seconds > 0 else None)
        except subprocess.TimeoutExpired:
            soft_timed_out = True
            handle.write(
                f"\n[gx-bindcraft] reached internal soft wall budget ({soft_wall_seconds}s); "
                "terminating campaign process group cleanly to publish partial cohort.\n"
            )
            handle.flush()
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=10)
            code = None
    finished = dt.datetime.now(dt.timezone.utc)
    shutil.rmtree(ipc, ignore_errors=True)

    campaign = out / "campaign"
    counts = {
        "trajectories_attempted": sum(count_pdbs(campaign / "Trajectory" / name)
                                      for name in ("Relaxed", "Clashing", "LowConfidence",
                                                   "Unrelaxed")),
        "trajectories_relaxed": count_pdbs(campaign / "Trajectory/Relaxed"),
        "mpnn_designs": csv_rows(campaign / "mpnn_design_stats.csv"),
        "accepted": count_pdbs(campaign / "Accepted"),
        "rejected": count_pdbs(campaign / "Rejected"),
        "final_rows": csv_rows(campaign / "final_design_stats.csv"),
    }
    if counts["trajectories_attempted"] == 0:
        raise SystemExit(
            f"bindcraft.py exited {code} without producing a single trajectory structure; see "
            f"{log.name}. No cohort is written: this method does not report a campaign that "
            "did not start.")

    accepted_dir = campaign / "Accepted"
    # Only a declared output reaches a Job's files/, and `campaign` is not one: declaring the
    # whole tree would publish every clashing trajectory, pickle and plot in it as a
    # first-class artifact. The accepted designs are copied into the declared `structures`
    # directory, which publishes each file as structures/<name>
    # (capabilities/manifest.py:82), so the path the cohort names is one a consumer can open.
    # Measured on 2026-11-30 before this: the cohort named campaign/Accepted/*.pdb and the Job
    # published only the cohort and the log, so mpnn-sequence-design and
    # rosetta-interface-filter could not consume an accepted design while the Job, the schema,
    # plugin verify and the acceptance case all reported success. The campaign path is kept
    # alongside, because which trajectory and which MPNN design a structure came from is in
    # that name and nowhere else.
    structures_dir = out / "structures"
    structures_dir.mkdir(parents=True, exist_ok=True)
    candidates = []
    for position, path in enumerate(sorted(accepted_dir.glob("*.pdb")) if accepted_dir.is_dir() else []):
        published = structures_dir / path.name
        shutil.copyfile(path, published)
        candidates.append({
            "candidate_id": f"bindcraft-{position:03d}",
            "chemistry": {"kind": "linear"},
            "structure": {"path": str(published.relative_to(out)),
                          "sha256": digest(published),
                          "campaign_path": str(path.relative_to(out))},
            "provenance_routes": [{"stage": "campaign", "capability": "bindcraft-binder-campaign@2"}],
            "scores": [], "filters": [],
        })

    cohort = {
        "schema": "gx.candidate_cohort/1",
        "cohort_id": f"bindcraft-{started:%Y%m%dT%H%M%SZ}",
        "target_id": spec.get("target_id"),
        "produced_by": {
            "capability": "bindcraft-binder-campaign@2", "env_id": "BindCraft",
            "model_identity": {"preset": preset.name, "preset_sha256": digest(preset),
                               "filter_set": filters.name, "filter_set_sha256": digest(filters),
                               "af2_params": str(root / "params")},
            "randomness": {"seed": None, "pinned": False,
                           "note": "BindCraft draws a fresh random seed and a fresh binder "
                                   "length per trajectory; a campaign is not reproducible "
                                   "trajectory for trajectory."},
        },
        "conditioning_applied": {
            "target_chain": chain, "hotspot_residues": hotspots,
            "hotspot_string_passed_upstream": hotspot_string,
            "numbering": "author numbering, as supplied in the TargetSpec and as BindCraft's "
                         "hotspot string is read",
            "binder_length_range": [args.binder_length_min, args.binder_length_max],
            "plotting_disabled": sorted(PLOTTING_OFF),
            "why_plotting_disabled": "save_design_animations renders the trajectory to MP4 "
                                     "through ffmpeg inside binder_hallucination, and a failure "
                                     "there propagates and ends an otherwise healthy campaign.",
        },
        "candidates": candidates,
        "denominators": {
            "generated": counts["trajectories_attempted"],
            "distinct_entities": len(candidates),
            "evaluated": counts["mpnn_designs"],
            "passed": counts["accepted"],
            **counts,
            "stage_counts": {"requested_final_designs": args.number_of_final_designs,
                             "max_trajectories_setting": args.max_trajectories},
        },
        "campaign_outcome": {
            "upstream_exit": code,
            "soft_wall_stopped": soft_timed_out,
            "soft_wall_seconds": soft_wall_seconds,
            "bounded_by": ("accepted-design target" if counts["accepted"] >= args.number_of_final_designs
                           else "relaxed-trajectory cap" if counts["trajectories_relaxed"] >= args.max_trajectories
                           else "the Job's wall clock"),
            "why_the_setting_is_not_a_bound": "max_trajectories counts PDBs in "
                                              "Trajectory/Relaxed, so it bounds successful "
                                              "trajectories and not attempts; a configuration "
                                              "that produces none never increments it.",
            "note": "A campaign that ran and accepted nothing is reported as such. It is not "
                    "an error and it is not a success: trajectories_attempted, "
                    "trajectories_relaxed, mpnn_designs and accepted are separate counts.",
        },
        "limitations": "A campaign's yield depends on iteration counts. Measured on this host, "
                       "a trajectory at 20 soft iterations takes about two minutes and is "
                       "triaged as clashing or low-confidence; upstream's default preset uses "
                       "75 soft iterations and a campaign to one accepted design is hours, not "
                       "minutes. An accepted design here is BindCraft's own verdict under its "
                       "own filters, not an orthogonal check.",
        "timing": {"started": started.isoformat(), "finished": finished.isoformat(),
                   "wall_seconds": round((finished - started).total_seconds(), 1)},
    }
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n",
                                               encoding="utf-8")
    print(json.dumps({"upstream_exit": code, **counts,
                      "bounded_by": cohort["campaign_outcome"]["bounded_by"],
                      "wall_seconds": cohort["timing"]["wall_seconds"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
