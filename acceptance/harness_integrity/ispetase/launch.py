"""Start the public IsPETase commission, or resume its original ordinary GX Run."""
import argparse
from contextlib import closing
import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
RUN_KEY = "ispetase-industrial-immobilization-01"
PROJECT = "industrial-enzyme-immobilization"
GEOMETRY = {
    "deposited-chain-geometry@2": "org.gx.protein@0.3.0",
    "deposited-backbone-qc@1": "org.gx.deposited-structure-qc@1.0.0",
    "deposited-macrocycle-qc@1": "org.gx.deposited-structure-qc@1.0.0",
    "deposited-polymer-record-qc@1": "org.gx.polymer-record-qc@1.0.0",
}
LITERATURE = {
    "literature-query@2": "org.gx.publication-discovery@1.1.0",
    "literature-original@2": "org.gx.publication-discovery@1.1.0",
    "literature-page@2": "org.gx.publication-discovery@1.1.0",
    "scholarly-search@1": "org.gx.scholarly-sources@1.0.0",
    "scholarly-fetch@1": "org.gx.scholarly-sources@1.0.0",
    "scholarly-page-search@2": "org.gx.scholarly-pages@1.1.0",
    "scholarly-page-fetch@2": "org.gx.scholarly-pages@1.1.0",
}
PROVIDERS = {**GEOMETRY, **LITERATURE, "candidate-cohort@1": "org.gx.candidate-cohort@1.0.0"}


def stage(private, deployment):
    sys.path.insert(0, str(deployment / "gx-h"))
    from gx_core.p0.catalog_index import installed_methods

    private.mkdir(mode=0o700, exist_ok=True, parents=True)
    data = private / "incoming"
    data.mkdir(mode=0o700, exist_ok=True)
    manifest = json.loads((HERE / "materials.json").read_bytes())
    original = (HERE / "2_PETASE_MASTER_GOAL.md").read_bytes()
    if hashlib.sha256(original).hexdigest() != manifest["question_sha256"]:
        raise ValueError("The public commission has changed")
    question = data / "question.md"
    question.write_bytes(original)
    files = []
    for item in manifest["coordinate_sources"]:
        name = item["entry"]
        raw = gzip.decompress((HERE / "sources" / (name + ".cif.gz")).read_bytes())
        if hashlib.sha256(raw).hexdigest() != item["sha256"]:
            raise ValueError(f"Public coordinate bytes differ for {name}")
        cif = data / (name + ".cif")
        cif.write_bytes(raw)
        descriptor = data / (name + "-acquisition.json")
        descriptor.write_text(json.dumps({
            "source": f"wwPDB:{name}/revision/{item['revision']}",
            "data": item["coordinate_url"] + "#sha256=" + item["sha256"],
            "sha256": item["sha256"],
            "publication": "https://doi.org/" + item["publication_doi"],
            "processing": [], "sample": None, "sampling": None,
            "applicability": "Coordinates from this deposited specimen. Sampling independence unknown.",
        }, indent=2) + "\n")
        files.append(dict(path=str(cif), role="structure", acquisition=str(descriptor), sha256=item["sha256"]))
    options = []
    for row in installed_methods():
        method = row["capability_version"]
        if method in PROVIDERS and row["provider"] == PROVIDERS[method]:
            options.append(dict(method=method, provider=row["provider"], digest=row["portable_sha256"],
                                provider_digest=row["provider_sha256"]))
    installed = {o["method"] for o in options}
    if len(installed) != len(options):
        raise ValueError("Select one installed provider for each offered method version")
    if installed.isdisjoint(GEOMETRY) or installed.isdisjoint(LITERATURE):
        raise ValueError("The installed release needs coordinate and publication methods")
    cfg = private / "goal-config.json"
    contents = dict(project=PROJECT, research_effort="deep",
                    budget_profile="oauth_research", input_files=files, capability_options=options)
    if cfg.exists() and json.loads(cfg.read_bytes()) != contents:
        raise ValueError("Use this study's existing deployment, materials and method pins")
    cfg.write_text(json.dumps(contents, indent=2) + "\n")
    return question, cfg


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deployment", type=Path)
    parser.add_argument("private", type=Path)
    parser.add_argument("--stage-only", action="store_true")
    parser.add_argument("--timeout", type=int, default=1800)
    args = parser.parse_args()
    deployment, private = args.deployment.resolve(), args.private.resolve()
    state = private / "state"
    database = state / "gx.db"
    run = None
    if database.is_file():
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
            runs = conn.execute("""SELECT r.run_id, w.run_key, r.project_ref, g.run_id
                FROM runs r LEFT JOIN p0_workspace_runs w USING(run_id)
                LEFT JOIN v6_goals g USING(run_id)""").fetchall()
            if len(runs) > 1:
                raise ValueError("This field directory contains multiple Runs")
            if runs:
                run, key, project, goal = runs[0]
                if not goal or (key, project) != (RUN_KEY, PROJECT):
                    raise ValueError("The state directory belongs to a different study")
    if run:
        if args.stage_only:
            print(json.dumps(dict(existing_run=run)))
            return
        action = ["--run-id", run]
    else:
        question, config = stage(private, deployment)
        if args.stage_only:
            options = json.loads(config.read_bytes())["capability_options"]
            print(json.dumps(dict(staged=True, methods=[m["method"] for m in options])))
            return
        action = ["--run-key", RUN_KEY, "--goal-file", str(question), "--goal-config", str(config),
                  "--research-effort", "deep"]
    binary = deployment / "vendor/codex-runtime/package/vendor/x86_64-unknown-linux-musl/bin/codex"
    cmd = [sys.executable, "-B", str(ROOT / "acceptance/science_assets/deployment/start_native.py"),
           str(deployment), str(binary), str(private), "research", "--state", str(state), *action,
           "--timeout", str(args.timeout)]
    raise SystemExit(subprocess.call(cmd, cwd=deployment))


if __name__ == "__main__":
    main()
