"""Share an instrument lookup only when its installed side data can be identified."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from acceptance.release_runtime import provision_runtime
from acceptance.harness_refactor.modules import research_study
from gx_core import config, contracts
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import manifest
from gx_core.domain import ids
from gx_core.errors import GxError
from gx_core.jobs import executor
from gx_core.jobs.service import JobService
from gx_core.p0 import manifest as execution, v6_jobs
from gx_core.persistence import store
from gx_core.plugins import cli as plugin_cli
from gx_core.plugins.catalog import package_digest


CAP = "instrument-series@1"
TEMPLATE = "{harness}/var/science-assets/gauge/level.bin"
HERE = Path(__file__).resolve().parent
PRODUCT = HERE.parents[2]


class SiteSnapshots(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        site = self.directory / "deployment"
        self.cli = site / "bin/gx-p0"
        release = site / "gx-h"
        release.mkdir(parents=True)
        provision_runtime(PRODUCT, site)
        for name in ("adapters", "contracts", "runtime", "workflows"):
            (release / name).symlink_to(config.HARNESS_ROOT / name, target_is_directory=True)
        shutil.copytree(config.HARNESS_ROOT / "gx_core", release / "gx_core", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(config.CONFIG_DIR, release / "config")
        (site / "bin").mkdir()
        shutil.copy2(PRODUCT / "bin/gx-p0", self.cli)
        catalog = release / "config/workflow_packages.json"
        catalog.write_text(json.dumps({**json.loads(catalog.read_bytes()), "plugins": []}))
        fixture = self.directory / "instrument"
        shutil.copytree(PRODUCT / "gx-h/tests/fixtures/v62_output", fixture)
        shutil.copy2(HERE / "read_gauge.py", fixture / "measure.py")
        capability = fixture / "series.json"
        bundle = json.loads(capability.read_bytes())
        method = bundle["manifest"]
        method["entry"]["argv_template"].insert(-1, "{data.0}")
        method["required_data"] = [TEMPLATE]
        method["applicable_domain"] = {"schema": "gx.science-domain/1", "randomness": {"mode": "deterministic"},
                                       "inputs": {"readings": {"json_fields": {"offset": {"min": 0}}}}}
        capability.write_text(json.dumps(bundle))
        plugin_cli._install(fixture, package_digest(fixture), release / "plugins/installed", catalog)
        for owner, key, value in ((config, "HARNESS_ROOT", release), (config, "CONFIG_DIR", release / "config"),
                                  (contracts, "HARNESS_ROOT", release), (manifest, "HARNESS_ROOT", release),
                                  (research_study, "PRODUCT", site)):
            self.enterContext(patch.object(owner, key, value))
        mounts = release / "var/science-assets"
        (mounts / "gauge").mkdir(parents=True)
        self.file = mounts / "gauge/level.bin"
        self.declaration = mounts / "gauge.sha256.json"
        self.bytes = bytes(1024 * 1024) + bytes.fromhex("1119")
        self.file.write_bytes(self.bytes)
        self.digest = hashlib.sha256(self.bytes).hexdigest()
        query = self.directory / "query.json"
        query.write_text(json.dumps({"offset": len(self.bytes) - 2}))
        settings = {"research_effort": "deep", "research_modules": ["ad_hoc@1"], "capability_collections": [],
                    "plugins": ["org.example.instrument-series@1.0.0"], "capabilities": [CAP],
                    "input_files": [{"role": "query", "path": str(query)}]}
        self.s = self.enterContext(research_study.ResearchStudy(self.directory / "study", spec_updates=settings))
        self.addCleanup(self.finish_jobs)

    def finish_jobs(self):
        with closing(store.open_store(self.s.state / "gx.db")) as conn:
            for job_id, in conn.execute("SELECT job_id FROM jobs"):
                JobService(conn).wait(job_id, timeout_seconds=15)

    def declare(self, *, read_only=True):
        self.declaration.write_text(json.dumps({"read_only": read_only, "files": {self.file.name: self.digest}}))
        self.file.chmod(0o444 if read_only else 0o644)

    def seats(self, count=2):
        study = self.s
        requests = []
        for name in ("east", "west", "north")[:count]:
            args = study.open_args(name, inputs=study.materials, caps=[CAP])
            args.update(module_id="ad_hoc", focus="data", expected_delivery="Report the selected gauge observation.")
            requests.append(study.call(study.lead, "gx_open_module", args, "open-" + name))
        nodes = []
        for seat, name in zip(requests, ("east", "west", "north")):
            worker = study.next_actor(seat["scope"])
            result = study.submit_node(worker, name, capability=CAP)
            nodes.append(result["resolved_ops"][0]["spec"]["node"])
        return requests, nodes

    def dispatch(self, conn, node_id):
        return v6_jobs._run_node(conn, v6_jobs._node(conn, self.s.run_id, node_id), JobService(conn), None)

    def test_shared_cpu_lookup_and_cold_warm_hit(self):
        self.declare()
        seats, (first, second) = self.seats()
        with patch.object(executor, "launch", wraps=executor.launch) as process, \
                patch.object(ids, "sha256_of_file", wraps=ids.sha256_of_file) as hashes:
            self.assertEqual(self.dispatch(self.s.conn, first), "dispatched")
            self.assertEqual(self.dispatch(self.s.conn, second), "subscribed")
            producer = self.s.settle(first)
            receiver = self.s.settle(second)
            self.assertEqual(process.call_count, 1)
            self.assertEqual(sum(Path(call.args[0]) == self.file for call in hashes.call_args_list), 1)
        admission = execution.read_manifest(self.s.conn, producer["job_id"])["admission"]
        self.assertEqual(admission["external_data_sha256"], {TEMPLATE: self.digest})
        self.assertEqual((producer["job_id"], producer["result_ref"]), (receiver["job_id"], receiver["result_ref"]))
        self.assertEqual(ArtifactService(self.s.conn).read_json(receiver["result_ref"]), {"reading": 4377})
        delivered = []
        for seat, node in zip(seats, (first, second), strict=True):
            follow = self.s.next_actor(seat["scope"])
            receipt, = self.s.brief(follow)["verified_jobs"]
            self.assertEqual((receipt["node_id"], receipt["job_id"], receipt["artifact_ref"]),
                             (node, producer["job_id"], producer["result_ref"]))
            delivered.append(follow.task_id)
        result = self.s.submit_node(follow, "again", capability=CAP)
        repeat = result["resolved_ops"][0]["spec"]["node"]
        self.s.stack.close()
        resumed = subprocess.run([sys.executable, "-B", str(self.cli), "research", "--state", str(self.s.state),
                                  "--run-id", self.s.run_id, "--timeout", "1"],
                                 env={**os.environ, "GX_CODEX_OFFLINE": "1"}, capture_output=True, text=True, timeout=30)
        self.assertIn(resumed.returncode, (0, 75), resumed.stderr + resumed.stdout)
        with closing(store.open_store(self.s.state / "gx.db")) as cold:
            row = v6_jobs._node(cold, self.s.run_id, repeat)
            self.assertEqual(row["status"], "REUSED")
            self.assertEqual((row["job_id"], row["result_ref"]), (producer["job_id"], producer["result_ref"]))
            self.assertEqual(cold.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
            self.assertEqual(cold.execute("SELECT count(*) FROM budget_reservations WHERE subject_kind='job' "
                                          "AND status='SETTLED'").fetchone()[0], 1)
            identity, = cold.execute("SELECT identity_json FROM v6_job_attempts WHERE node_id=?", (repeat,)).fetchone()
            self.assertEqual(json.loads(identity)["required_data_sha256"], {TEMPLATE: self.digest})
            if target := os.environ.get("GX_SITE_SNAPSHOT_TRACE"):
                Path(target).write_text(json.dumps({"run": self.s.run_id, "side_data_bytes": len(self.bytes),
                    "side_data_sha256": self.digest, "reading": 4377, "nodes": [first, second, repeat],
                    "delivered_tasks": delivered, "job": row["job_id"], "artifact": row["result_ref"],
                    "launches": process.call_count, "settled_job_reservations": 1, "cold_status": row["status"]},
                    indent=2) + "\n")

    def test_mutable_archive_with_known_digest_keeps_separate_physical_jobs(self):
        self.declare(read_only=False)
        _, nodes = self.seats()
        rows = [self.s.settle(n) for n in nodes]
        self.assertEqual([row["status"] for row in rows], ["SUCCEEDED", "SUCCEEDED"])
        self.assertEqual(len({row["job_id"] for row in rows}), 2)

    def test_replaced_or_truncated_pin_rejects_before_reuse_or_new_launch(self):
        self.declare()
        _, (first, second, third) = self.seats(3)
        self.assertEqual(self.dispatch(self.s.conn, first), "dispatched")
        job = v6_jobs._node(self.s.conn, self.s.run_id, first)["job_id"]
        self.assertEqual(JobService(self.s.conn).wait(job, 15)["status"], "SUCCEEDED")
        self.dispatch(self.s.conn, first)
        # The later nodes can have frozen their work before a site update or restart.
        for node_id in (second, third):
            node = v6_jobs._node(self.s.conn, self.s.run_id, node_id)
            v6_jobs._compile(self.s.conn, node, json.loads(node["spec_json"])["inputs"])
        modified = self.file.with_suffix(".new")
        modified.write_bytes(self.bytes[:-2] + bytes.fromhex("0002"))
        os.replace(modified, self.file)
        with self.assertRaisesRegex(GxError, "snapshot"):
            self.dispatch(self.s.conn, second)
        self.file.write_bytes(b"truncated below one MiB")
        with self.assertRaisesRegex(GxError, "snapshot"):
            self.dispatch(self.s.conn, third)
        self.assertEqual(self.s.conn.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
        self.assertEqual(self.s.conn.execute("SELECT count(*) FROM events WHERE kind='v6.node.subscribed'").fetchone()[0], 0)

    def test_previously_compiled_unpinned_node_keeps_its_own_job(self):
        _, (old, new) = self.seats()
        node = v6_jobs._node(self.s.conn, self.s.run_id, old)
        v6_jobs._compile(self.s.conn, node, json.loads(node["spec_json"])["inputs"])
        before, = self.s.conn.execute("SELECT identity_json FROM v6_job_attempts WHERE node_id=?", (old,)).fetchone()
        self.assertIsNone(json.loads(before)["required_data_sha256"])
        self.declare()
        rows = [self.s.settle(n) for n in (old, new)]
        self.assertEqual(len({row["job_id"] for row in rows}), 2)
        self.assertEqual([row["status"] for row in rows], ["SUCCEEDED", "SUCCEEDED"])
        after, = self.s.conn.execute("SELECT identity_json FROM v6_job_attempts WHERE node_id=?", (old,)).fetchone()
        self.assertEqual(before, after)

    def test_recovered_created_job_releases_hold_if_snapshot_changed_before_first_launch(self):
        self.declare()
        _, (node,) = self.seats(1)
        with patch.object(JobService, "_start", side_effect=InterruptedError("driver stopped after admission")), \
                self.assertRaises(InterruptedError):
            self.dispatch(self.s.conn, node)
        job, status = self.s.conn.execute("SELECT job_id,status FROM jobs").fetchone()
        self.assertEqual(status, "CREATED")
        changed = self.file.with_suffix(".new")
        changed.write_bytes(b"truncated while the driver was stopped")
        os.replace(changed, self.file)
        with closing(store.open_store(self.s.state / "gx.db")) as cold, \
                patch.object(executor, "launch", wraps=executor.launch) as launch:
            try:
                self.dispatch(cold, node)
            except GxError as exc:
                self.assertIn("snapshot", exc.message.lower())
            self.assertEqual(JobService(cold).wait(job, 15)["status"], "FAILED")
            self.assertEqual(launch.call_count, 0)
            hold, = cold.execute("SELECT status FROM budget_reservations WHERE subject_kind='job'").fetchone()
            self.assertEqual(hold, "RELEASED")
