"""Replay the signed CPU consumer using sealed job inputs and a disposable GX state."""
import argparse
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing

from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.jobs.service import JobService
from gx_core.p0 import manifest, v6_jobs
from gx_core.persistence import store


def run(archive, job_id, out):
    # Never reopen a historical job in the archived database or stage files under it.
    with tempfile.TemporaryDirectory(prefix="gx-consensus-cpu-") as scratch:
        root = Path(scratch)
        with closing(sqlite3.connect(archive.joinpath("gx.db").as_uri() + "?mode=ro", uri=True)) as old:
            with closing(sqlite3.connect(root / "gx.db")) as target:
                old.backup(target)
        shutil.copytree(archive / "artifacts", root / "artifacts")
        os.environ["GX_STATE_DIR"] = str(root)
        with closing(store.open_store(root / "gx.db")) as conn:
            assets = ArtifactService(conn)
            prior = manifest.read_manifest(conn, job_id)
            original = conn.execute("SELECT * FROM v6_nodes WHERE job_id=?", (job_id,)).fetchone()
            spec = json.loads(original["spec_json"])
            run_id, branch = original["run_id"], original["branch_id"]
            frozen = {i["role"]: i for i in prior["admission"]["inputs"]}
            argv = json.loads((archive / "jobs" / job_id / "spec.json").read_text())["argv"]
            # Replay the original registered worker and exact published bytes for the control.
            old_argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve().parents[1] /
                "plugins/installed/org.gx.eval-cards.macrocycle/1.2.0/job-scripts" / Path(argv[3]).name), *argv[4:]]
            raw_dir = root / "raw-replay"
            raw_dir.mkdir()
            for role, entry in frozen.items():
                k = old_argv.index("--" + role.replace("_", "-"))
                old_argv[k + 1] = str(assets.path_of(entry["artifact_ref"]))
            old_argv[old_argv.index("--out") + 1] = str(raw_dir)
            subprocess.run(old_argv, check=True, capture_output=True)
            control = json.loads((raw_dir / "consensus-verdict.json").read_text())
            archived = assets.read_json(original["result_ref"])
            for field in ("consensus_disposition", "missing_requirements", "promotable",
                          "direct_inter_model_ligand_rmsd_angstrom", "inter_model_rmsd_status"):
                assert archived[field] == control[field], (job_id, field, archived[field], control[field])
            (out / f"{job_id}-before.json").write_text(json.dumps(control, indent=2) + "\n")

            # Reconstruct an open admission in this private copy. Preserve the signed
            # graph, branch, original node, all sealed outputs, and producer receipts.
            node_id = "node_" + ids.sha256_of_obj([job_id, "cpu-replay"])[:32]
            spec.update(node=node_id, independent_repeat=True)
            with store.transaction(conn):
                conn.execute("UPDATE runs SET status='ACTIVE' WHERE run_id=?", (run_id,))
                conn.execute("UPDATE v6_goals SET status='OPEN' WHERE run_id=?", (run_id,))
                # Run close settled this funding hold. Restore its pre-close state
                # for the CPU replay, retaining the account limits and spent usage.
                conn.execute("""UPDATE budget_reservations SET status='HELD' WHERE reservation_ref =
                             (SELECT 'fund:' || budget_ref FROM runs WHERE run_id=?)""", (run_id,))
                conn.execute("""INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref,
                             spec_json, operation_key) VALUES(?,?,?,?,?,?,?)""",
                             (node_id, run_id, branch, original["version"], original["decision_ref"],
                              json.dumps(spec), f"v6.node:{node_id}"))
            service = JobService(conn)
            node = v6_jobs._node(conn, run_id, node_id)
            v6_jobs._run_node(conn, node, service, None)
            result_id = v6_jobs._node(conn, run_id, node_id)["job_id"]
            if not result_id:
                raise AssertionError("CPU replay did not reach the job owner")
            result = service.wait(result_id, timeout_seconds=60)
            if result["status"] != "SUCCEEDED":
                raise AssertionError(str(result))
            proof = manifest.read_manifest(conn, result_id)
            result_ref = next(i["artifact_ref"] for i in proof["completion"]["outputs"]
                              if i["output_name"] == "consensus-verdict.json")
            updated = assets.read_json(result_ref)
            (out / f"{job_id}-after.json").write_text(json.dumps(updated, indent=2) + "\n")
            if updated["direct_inter_model_ligand_rmsd_angstrom"] != control["direct_inter_model_ligand_rmsd_angstrom"]:
                raise AssertionError("The adapter changed the coordinate measurement")
            ports = {}
            for i in proof["admission"]["inputs"]:
                role = i["role"]
                ports[role] = {**i, "source": frozen[role]}
                if role in ("primary_cohort", "secondary_cohort"):
                    doc = assets.read_json(i["artifact_ref"])
                    ports[role]["representation"] = doc["input_representation"]
                    (out / f"{job_id}-{role}.json").write_bytes(assets.read_bytes(i["artifact_ref"]))
                    assert doc["input_representation"]["source"]["sha256"] == frozen[role]["sha256"]
            (out / f"{job_id}-execution.json").write_text(json.dumps(proof, indent=2) + "\n")
            return {"archived_job": job_id, "replayed_job": result_id, "ports": ports,
                    "admission_sha256": proof["admission_hash"], "settlement_sha256": proof["manifest_hash"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("job_id")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(args.archive.resolve()):
        parser.error("Choose an output directory outside the sealed archive.")
    args.output.mkdir(parents=True, exist_ok=True)
    receipt = run(args.archive.resolve(), args.job_id, args.output)
    print(json.dumps(receipt, indent=2))
